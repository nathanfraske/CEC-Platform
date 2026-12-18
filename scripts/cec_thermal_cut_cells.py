"""Conservative thermal control volumes for isolated drilled cut cells.

An unbroken centre strip may miss a corner of real board. A single
temperature column there would exchange heat only with ambient. Split the
material geometrically and join each fragment through an actual open face.
This never changes the conductor polygons or the electrical mesh.
"""

from functools import lru_cache

import numpy as np
import shapely as sh
from scipy import sparse as sp


def recover_unsampled(grid, substrate, coverage):
    """Verify apparently empty cells against the actual drilled substrate.

    A thin corner between two rays can still receive part of an electrical
    triangle. Keep its exact area and require the usual face-connected host.
    """
    empty = np.flatnonzero(coverage <= 1e-10)
    if not len(empty):
        return empty, np.empty(0, dtype=object)
    sh.prepare(substrate)
    x, y = [
        grid.frame[i] + (grid.offset[i] + np.arange(n + 1)) * grid.step[i]
        for i, n in enumerate(grid.dims)
    ]
    cells, shapes = [], []
    for start in range(0, len(empty), 8192):
        batch = empty[start : start + 8192]
        j, i = np.divmod(batch, grid.dims[0])
        boxes = sh.box(x[i], y[j], x[i + 1], y[j + 1])
        hit = sh.intersects(substrate, boxes)
        for cell, box in zip(batch[hit], boxes[hit], strict=True):
            part = substrate.intersection(box)
            if part.area > 0:
                if len(cells) >= 20000:
                    raise ValueError("thermal_cut_cell_budget")
                cells.append(cell)
                shapes.append(part)
    coverage[empty] = 0.0
    ids = np.asarray(cells, int)
    parts = np.asarray(shapes, object)
    coverage[ids] = sh.area(parts) / (grid.area * 1e6)
    return ids, parts


def _pieces(grid, domain, holes, active, sx, sy):
    nx, ny = grid.dims
    weak = (sx + sy + np.roll(sx, 1) + np.roll(sy, nx)) == 0
    isolated = np.flatnonzero(active & weak)
    if len(isolated) > 20000:
        raise ValueError("thermal_cut_cell_budget")
    if not len(isolated):
        return {}
    bores = [h.bore for h in holes]
    tree = sh.STRtree(bores)
    x, y = [
        grid.frame[i] + (grid.offset[i] + np.arange(n + 1)) * grid.step[i]
        for i, n in enumerate(grid.dims)
    ]

    @lru_cache(maxsize=4096)
    def parts(cell):
        j, i = divmod(cell, nx)
        rect = sh.box(x[i], y[j], x[i + 1], y[j + 1])
        material = domain.intersection(rect)
        for index in tree.query(rect):
            material = material.difference(bores[index])
        pieces = [q for q in sh.get_parts(material) if q.area > 0]
        if not pieces or any(q.geom_type != "Polygon" or not q.is_valid for q in pieces):
            raise ValueError(f"invalid_thermal_fragment:{grid.point(cell)}")
        return pieces

    groups = {}
    for cell in isolated:
        j, i = divmod(cell, nx)
        members = []
        for shape in parts(cell):
            best = 0.0
            host = None
            for delta, ok in ((-1, i > 0), (1, i < nx - 1), (-nx, j > 0), (nx, j < ny - 1)):
                other = cell + delta
                if ok and active[other] and not weak[other]:
                    candidates = parts(other)
                    if len(candidates) != 1:
                        continue
                    face = shape.intersection(candidates[0])
                    if face.area == 0 and face.length > best:
                        best = face.length
                        host = other
            if host is None:
                raise ValueError(f"unresolved_thermal_fragment:{grid.point(cell)}")
            members.append((host, shape))
        groups[cell] = members
    return groups


class CutCells:
    def __init__(self, grid, domain, holes, active, sx, sy):
        self.groups = _pieces(grid, domain, holes, active, sx, sy)
        self.assigned = np.zeros(grid.n, bool)
        old, hosts, shares = [], [], []
        for i, members in self.groups.items():
            self.assigned[i] = True
            total = sum(p.area for _, p in members)
            for host, p in members:
                old.append(i)
                hosts.append(host)
                shares.append(p.area / total)
        self.old = np.asarray(old, dtype=int)
        self.hosts = np.asarray(hosts, dtype=int)
        self.shares = np.asarray(shares)
        # More than one remaining patch on a connected board indicates
        # missing lateral support beyond one-cell agglomeration.
        on = np.flatnonzero(active & ~self.assigned)
        right, below = np.flatnonzero(sx), np.flatnonzero(sy)
        a = np.r_[right, below]
        b = np.r_[right + 1, below + grid.dims[0]]
        graph = sp.csr_matrix((np.ones(len(a), bool), (a, b)), shape=(grid.n, grid.n))
        count, labels = sp.csgraph.connected_components(graph[on][:, on], directed=False)
        if count != 1:
            if not count:
                raise ValueError("empty_heat_domain")
            item = on[np.flatnonzero(labels != np.bincount(labels).argmax())[0]]
            raise ValueError(f"disconnected_thermal_substrate:{count}:{grid.point(item)}")

    def aggregate(self, values):
        """Conserve a sampled extensive quantity such as area or vertical conductance."""
        if not self.groups:
            return values
        result = values.copy()
        result[self.assigned] = 0.0
        np.add.at(result, self.hosts, values[self.old] * self.shares)
        if not np.isclose(result.sum(), values.sum(), rtol=1e-12, atol=1e-16):
            raise ValueError("thermal_fragment_accounting")
        return result

    def locate(self, ids, xy):
        """Point heat and temperature feedback must use the same host."""
        if not self.groups:
            return ids
        for index in np.flatnonzero(self.assigned[ids]):
            p = sh.Point(xy[index])
            matches = {host for host, part in self.groups[ids[index]] if part.distance(p) < 1e-9}
            if len(matches) != 1:
                raise ValueError(f"ambiguous_thermal_fragment_deposit:{p}")
            ids[index] = matches.pop()
        return ids

    def distribute(self, ids, areas, land):
        if not self.groups:
            return ids, areas
        selected = self.assigned[ids]
        if not selected.any():
            return ids, areas
        add = []
        for index in np.flatnonzero(selected):
            for host, p in self.groups[ids[index]]:
                a = p.intersection(land).area
                if a > 0:
                    add.append((host, a))
        ids = np.r_[ids[~selected], np.asarray([i for i, _ in add], int)]
        areas = np.r_[areas[~selected], np.asarray([a for _, a in add])]
        return ids, areas

    def report(self, grid, coverage):
        return dict(
            columns=len(self.groups),
            pieces=len(self.hosts),
            area_mm2=float(coverage[self.assigned].sum() * grid.area * 1e6),
            examples=[
                dict(cell_mm=grid.point(int(i)), host_mm=grid.point(int(h)), area_share=float(w))
                for i, h, w in zip(self.old[:6], self.hosts[:6], self.shares[:6])
            ],
        )
