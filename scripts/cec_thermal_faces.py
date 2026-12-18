"""Native-metal support for the electrical and thermal sheet stencils.

The center raster supplies candidate nodes. A pair of occupied pixels does
not by itself imply a conductive edge. At each boundary cell clip the metal
to the cell, keep a single connected fragment and measure the shared line.
A finer mesh may recover omitted fragments. Nothing here joins them.
"""

from collections import defaultdict
import numpy as np
import shapely as sh

from cec_filled_geometry import clip_rectangle, polygons, verify_boundary


def conductors(
    board, layers, nets, include_traces, check, *, region=None, arc_evidence=None, fill_audit=None
):
    import pcbnew as k
    from cec_assembly_envelope import polygon_from_native

    parts = defaultdict(list)
    for zone in board.Zones():
        net = zone.GetNetname()
        if (
            net not in nets
            or zone.GetIsRuleArea()
            or not any(zone.IsOnLayer(lid) for lid in layers)
        ):
            continue
        if not zone.IsFilled() or zone.NeedRefill():
            raise ValueError("thermal_fresh_zone_fill_required:" + net)
        for lid, name in layers.items():
            if zone.IsOnLayer(lid):
                check()
                poly = zone.GetFilledPolysList(lid)
                if poly.OutlineCount():
                    islands = []
                    for index, shape in polygons(zone, name, poly, region):
                        if fill_audit is not None:
                            check()
                            verify_boundary(zone, name, poly, index, shape, fill_audit)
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
    off_center = empty = 0
    samples = []
    split_samples = []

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
                    if len(split_samples) < 8:
                        split_samples.append(
                            dict(
                                xy_mm=[float(grid.xc[xx]), float(grid.yc[yy])],
                                fragments=len(pieces),
                            )
                        )
                center = sh.Point(grid.xc[xx], grid.yc[yy])
                p = min(pieces, key=lambda g: (g.distance(center), -g.area), default=sh.Polygon())
            if p.is_empty:
                empty += 1
            elif not inside[loc]:
                off_center += 1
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
        empty_cells=empty,
        off_center_cells=off_center,
        exact_clip_retries=retries,
        verified_boundary_ties=verified_ties,
        boundary_tie_samples=samples,
        split_cells=split,
        split_cell_samples=split_samples,
        blocked_links=blocked,
        narrowed_links=narrowed,
    )


def _drill_voids(board, layers, check):
    """Circumscribe nominal bore voids on pierced foils, including slotted pads."""
    import pcbnew as k
    from cec_assembly_envelope import polygon_from_native

    voids = defaultdict(list)
    for item in [*board.GetPads(), *board.GetTracks()]:
        if isinstance(item, k.PCB_VIA):
            check()
            p = item.GetPosition()
            radius = item.GetDrillValue() / 2e6
            # Circumscribed 64-gon. Do not credit plating inside the bore.
            hole = sh.Point(p.x / 1e6, p.y / 1e6).buffer(radius / np.cos(np.pi / 64), quad_segs=16)
            span = [name for lid, name in layers.items() if item.IsOnLayer(lid)]
        elif isinstance(item, k.PAD) and item.HasHole():
            check()
            poly = k.SHAPE_POLY_SET()
            if not item.TransformHoleToPolygon(poly, 0, 1000, k.ERROR_OUTSIDE):
                raise ValueError("thermal_drill_geometry:" + item.m_Uuid.AsString())
            hole = polygon_from_native(poly)
            span = layers.values()
        else:
            continue
        if hole.is_empty or not hole.is_valid:
            raise ValueError("thermal_drill_geometry:" + item.m_Uuid.AsString())
        for name in span:
            voids[name].append(hole)
    return voids


def heat_links(metals, grid, sheet_W_K, raster, check, *, voids=None, domain=None):
    """Sum supported sheet conductance at each east/south face.

    Each foil and net contributes independently. Evaluate the complete metal,
    including inactive islands. A shared cell of the 2-D through-thickness
    model still has one temperature, even for separate conductors within it.
    """
    links = np.zeros((2, grid.n))
    audit = dict(
        basis="same_net_same_foil_clipped_faces",
        through_thickness_isothermal=True,
        positive_faces=0,
        blocked_links=0,
        narrowed_links=0,
        split_cells=0,
        unresolved_sheets=0,
        unresolved_sheet_samples=[],
        split_cell_samples=[],
        drill_sections=0,
        drill_rim_cells=0,
        exact_clip_retries=0,
    )
    for name, conductance in sheet_W_K.items():
        check()
        holes = (voids or {}).get(name, [])
        audit["drill_sections"] += len(holes)
        tree = sh.STRtree(holes) if holes else None
        occupied = np.zeros_like(links)
        for (net, layer), shape in metals.items():
            if layer != name:
                continue
            check()
            if domain is not None and not domain.covers(shape):
                shape = shape.intersection(domain)
            if shape.is_empty or shape.area == 0:
                continue
            # Barrel heat is deposited in cells crossed by the wall. Their
            # centers can sit inside a bore. Use the undrilled land only for
            # candidate selection, then clip every face to the pierced foil.
            # A wholly empty cell has no supported face in any direction.
            mask = raster([shape], grid)
            if tree is not None:
                selected = tree.query(shape, predicate="intersects")
                if len(selected):
                    shape = shape.difference(sh.union_all(tree.geometries.take(selected)))
            if shape.is_empty or shape.area == 0:
                continue
            sampled = np.count_nonzero(mask)
            if sampled:
                fractions, evidence = face_widths(shape, mask, grid, check)
                audit["drill_rim_cells"] += evidence["off_center_cells"]
                sampled -= evidence["empty_cells"] + evidence["off_center_cells"]
            # Retain the refinement hold if the whole sheet lacks even one
            # directly sampled metal center. Rim fragments cannot clear it.
            if not sampled:
                audit["unresolved_sheets"] += 1
                if len(audit["unresolved_sheet_samples"]) < 12:
                    audit["unresolved_sheet_samples"].append(
                        dict(net=net, foil=name, area_mm2=shape.area, bounds_mm=list(shape.bounds))
                    )
                continue
            for row in evidence["split_cell_samples"]:
                if len(audit["split_cell_samples"]) < 12:
                    audit["split_cell_samples"].append(dict(net=net, foil=name, **row))
            for key in ("split_cells", "blocked_links", "narrowed_links", "exact_clip_retries"):
                audit[key] += evidence[key]
            # face_widths leaves non-candidate entries at unity. Only use
            # actual neighbors in this sheet, never the next row's first cell.
            east, south = occupied.reshape(2, grid.ny, grid.nx)
            fx, fy = fractions.reshape(2, grid.ny, grid.nx)
            east[:, :-1] += fx[:, :-1] * (mask[:, :-1] & mask[:, 1:])
            south[:-1] += fy[:-1] * (mask[:-1] & mask[1:])
        audit["positive_faces"] += int(np.count_nonzero(occupied))
        links += conductance * np.minimum(occupied, 1.0)
    return links, audit


def board_heat_links(board, layers, grid, sheet_W_K, raster, include_traces, check, use_outline):
    from cec_thermal_domain import outline_shape

    nets = {item.GetNetname() for item in [*board.Zones(), *board.GetTracks(), *board.GetPads()]}
    arcs = []
    sheets = conductors(board, layers, nets, include_traces, check, arc_evidence=arcs)
    links, evidence = heat_links(
        sheets,
        grid,
        sheet_W_K,
        raster,
        check,
        voids=_drill_voids(board, layers, check),
        domain=outline_shape(board) if use_outline else None,
    )
    evidence["arc_envelopes"] = arcs
    return links, evidence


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
