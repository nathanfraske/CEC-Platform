"""Native-metal support for the electrical sheet stencil.

The center raster supplies candidate nodes. A pair of occupied pixels does
not by itself imply a conductive edge. At each boundary cell clip the metal
to the cell, keep a single connected fragment and measure the shared line.
A finer mesh may recover omitted fragments. Nothing here joins them.
"""

from collections import defaultdict
import numpy as np
import shapely as sh

from cec_filled_geometry import InvalidNativeFill, clip_rectangle, rings


def conductors(board, layers, nets, include_traces, check, *, region=None, arc_evidence=None):
    import pcbnew as k
    from cec_assembly_envelope import polygon_from_native

    parts = defaultdict(list)
    for zone in board.Zones():
        net = zone.GetNetname()
        if net not in nets or zone.GetIsRuleArea():
            continue
        if not zone.IsFilled() or zone.NeedRefill():
            raise ValueError("thermal_fresh_zone_fill_required:" + net)
        for lid, name in layers.items():
            if zone.IsOnLayer(lid):
                check()
                poly = zone.GetFilledPolysList(lid)
                if poly.OutlineCount():
                    # Fractured KiCad contours can contain a cut to a void.
                    copy = k.SHAPE_POLY_SET(poly)
                    copy.Unfracture()
                    islands = []
                    for i, shell, holes in rings(zone, name, copy, region):
                        shape = sh.Polygon(shell.exterior, [h.exterior for h in holes])
                        if not shape.is_valid:
                            raise InvalidNativeFill(zone, name, i, None, sh.is_valid_reason(shape))
                        islands.append(shape)
                    if islands:
                        parts[net, name].append(sh.union_all(islands))
    for item in [*board.GetPads(), *board.GetTracks()]:
        net = item.GetNetname()
        if net not in nets:
            continue
        check()
        surface = isinstance(item, (k.PAD, k.PCB_VIA))
        if not include_traces and not surface:
            continue
        for lid, name in layers.items():
            if not item.IsOnLayer(lid) or (surface and not item.FlashLayer(lid)):
                continue
            poly = k.SHAPE_POLY_SET()
            item.TransformShapeToPolygon(poly, lid, 0, 1000, k.ERROR_INSIDE)
            try:
                shape = polygon_from_native(poly)
            except (sh.errors.GEOSException, ValueError):
                if not isinstance(item, k.PCB_ARC):
                    raise
                shape = None
            if shape is None or not shape.is_valid or shape.is_empty or shape.area <= 0:
                if not isinstance(item, k.PCB_ARC):
                    raise ValueError("thermal_invalid_native_conductor:" + item.m_Uuid.AsString())
                from cec_arc_copper import arc_bounds
                from shapely.affinity import scale

                bounds, proof = arc_bounds(item, check=check)
                # Only guaranteed material can support an electrical sheet face.
                shape = scale(bounds[False], xfact=1e-6, yfact=1e-6, origin=(0, 0))
                if arc_evidence is not None:
                    arc_evidence.append(dict(proof, foil=name, envelope="lower"))
            parts[net, name].append(shape)
    result = {}
    for key, pieces in parts.items():
        check()
        merged = sh.union_all(pieces)
        if not merged.is_valid:
            raise ValueError("thermal_invalid_sheet_metal:" + key[0])
        result[key] = merged
    return result


def face_widths(metal, mask, grid, check):
    """Return positive east/south fractions and an auditable cut count.

    Interior cells need no clipping. Use the very same edge coordinate at
    both sides of a cut to avoid artificial hairline gaps at floating pitches.
    """
    h = grid.grid_mm
    xe = grid.xmin + np.arange(grid.nx + 1) * h
    ye = grid.ymin + np.arange(grid.ny + 1) * h
    if metal is None or metal.is_empty:
        raise ValueError("thermal_occupied_layer_without_metal")
    if not metal.is_valid:
        raise ValueError("thermal_invalid_sheet_metal:" + sh.is_valid_reason(metal))
    boundary = metal.boundary
    sh.prepare(boundary)
    sh.prepare(metal)
    partial = {}
    split = retries = verified_ties = 0
    samples = []

    def record_tie(label, proof):
        nonlocal verified_ties
        verified_ties += 1
        if len(samples) < 8:
            samples.append(dict(cell=list(map(int, label)), **proof))

    occupied = np.flatnonzero(mask)
    for i in range(0, len(occupied), 4096):
        check()
        at = occupied[i : i + 4096]
        y, x = np.divmod(at, grid.nx)
        cells = sh.box(xe[x], ye[y], xe[x + 1], ye[y + 1])
        inside = sh.contains_xy(metal, grid.xc[x], grid.yc[y])
        cuts = sh.intersects(boundary, cells) | ~inside
        if not cuts.any():
            continue
        # Fast rectangular clipping first. Retry an invalid clip with full overlay.
        for loc in np.flatnonzero(cuts):
            xx, yy = x[loc], y[loc]
            p, retried = clip_rectangle(
                metal,
                (xe[xx], ye[yy], xe[xx + 1], ye[yy + 1]),
                cells[loc],
                (xx, yy),
                center_test=(grid.xc[xx], grid.yc[yy], bool(inside[loc])),
                on_boundary_tie=record_tie,
            )
            retries += retried
            if p.geom_type != "Polygon":
                pieces = [g for g in sh.get_parts(p) if g.area > 1.0e-12]
                if len(pieces) > 1:
                    split += 1
                center = sh.Point(grid.xc[xx], grid.yc[yy])
                p = min(pieces, key=lambda g: (g.distance(center), -g.area), default=sh.Polygon())
            partial[int(at[loc])] = p
    fractions = np.ones((2, grid.n), dtype=np.float32)
    edges = set()
    for a in partial:
        y, x = divmod(a, grid.nx)
        if x:
            edges.add((0, a - 1))
        if y:
            edges.add((1, a - grid.nx))
        if x + 1 < grid.nx:
            edges.add((0, a))
        if y + 1 < grid.ny:
            edges.add((1, a))
    blocked = narrowed = 0
    for i, (direction, a) in enumerate(edges):
        if i % 512 == 0:
            check()
        b = a + (grid.nx if direction else 1)
        if not mask.flat[a] or not mask.flat[b]:
            continue
        y, x = divmod(a, grid.nx)
        if direction:
            face = sh.LineString([(xe[x], ye[y + 1]), (xe[x + 1], ye[y + 1])])
        else:
            face = sh.LineString([(xe[x + 1], ye[y]), (xe[x + 1], ye[y + 1])])
        for cell in (a, b):
            if cell in partial:
                face = face.intersection(partial[cell])
        frac = min(1.0, face.length / h)
        if frac < 1.0e-6:
            frac = 0.0
            blocked += 1
        elif frac < 0.99999:
            narrowed += 1
        fractions[direction, a] = frac
    return fractions, dict(
        checked_partial_cells=len(partial),
        exact_clip_retries=retries,
        verified_boundary_ties=verified_ties,
        boundary_tie_samples=samples,
        split_cells=split,
        blocked_links=blocked,
        narrowed_links=narrowed,
    )


def components(mask, fractions):
    """Connectivity with only the same positive faces used by the DC solve."""
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components

    flat = np.flatnonzero(mask)
    index = np.full(mask.size, -1, dtype=np.int32)
    index[flat] = np.arange(len(flat))
    rows, cols = [], []
    for direction, step in enumerate((1, mask.shape[1])):
        a = flat[fractions[direction, flat] > 0]
        if not direction:
            a = a[a % mask.shape[1] != mask.shape[1] - 1]
        a = a[a + step < mask.size]
        a = a[index[a + step] >= 0]
        rows.append(index[a])
        cols.append(index[a + step])
    i, j = np.concatenate(rows), np.concatenate(cols)
    g = coo_matrix((np.ones(len(i), dtype=bool), (i, j)), shape=(len(flat), len(flat)))
    count, labels = connected_components(g, directed=False)
    index[flat] = labels + 1
    index[~mask.ravel()] = 0
    return index.reshape(mask.shape), count
