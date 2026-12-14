"""Local three-dimensional electrostatic patch. All unanchored electrodes float."""

import math
from types import SimpleNamespace

import numpy as np
import shapely as sh
from scipy.sparse import coo_matrix
from scipy.sparse.linalg import splu

from .bus_budget import scalar

EPS = 8.8541878128e-3  # pF/mm


def native_parts(native, case):
    import pcbnew as k
    from cec_assembly_envelope import polygon_from_native
    from cec_kelvin_copper_cut import _simple_drill
    from cec_thermal_faces import conductors
    from .return_mesh import _shape

    board = native.board
    region = sh.box(*case["bounds_mm"])
    if not region.is_valid or region.area <= 0:
        raise ValueError("invalid_patch_bounds")
    first = native.layers.index(case["layers"][0])
    names = case["layers"]
    if not 2 <= len(names) <= 10 or native.layers[first : first + len(names)] != names:
        raise ValueError("consecutive_patch_layers_required")
    layers = {board.GetLayerID(name): name for name in names}
    outline = k.SHAPE_POLY_SET()
    if not board.GetBoardPolygonOutlines(outline, False) or not polygon_from_native(outline).covers(
        region
    ):
        raise ValueError("patch_needs_closed_board_domain")

    def inside(t):
        box = t.GetBoundingBox()
        return region.intersects(
            sh.box(
                box.GetLeft() / 1e6, box.GetTop() / 1e6, box.GetRight() / 1e6, box.GetBottom() / 1e6
            )
        )

    tracks = [t for t in board.GetTracks() if inside(t)]
    pads = [p for p in board.GetPads() if inside(p)]
    zones = [z for z in board.Zones() if not z.GetIsRuleArea() and inside(z)]
    if any(d.GetLayer() in layers and inside(d) for d in board.GetDrawings()):
        raise ValueError("unsupported_copper_drawing")
    local = SimpleNamespace(GetTracks=lambda: tracks, GetPads=lambda: pads, Zones=lambda: zones)
    nets = {i.GetNetname() for i in tracks + pads + zones}
    sheets = conductors(local, layers, nets, True, lambda: None, region=region)
    holes = []
    copper = list(board.GetEnabledLayers().CuStack())
    for obj in tracks + pads:
        if not isinstance(obj, k.PCB_VIA) and not (isinstance(obj, k.PAD) and obj.HasHole()):
            continue
        if not _simple_drill(obj, copper):
            raise ValueError("unmodeled_patch_drill")
        polygon = k.SHAPE_POLY_SET()
        obj.GetEffectiveHoleShape().TransformToPolygon(polygon, 1000, k.ERROR_OUTSIDE)
        hole = polygon_from_native(polygon)
        if not hole.is_valid or hole.is_empty:
            raise ValueError("invalid_patch_drill")
        if hole.intersects(region):
            plated = isinstance(obj, k.PCB_VIA) or obj.GetAttribute() == k.PAD_ATTRIB_PTH
            holes.append((hole, obj, plated))
    voids = sh.union_all([h for h, _, _ in holes])
    parts = []
    for (net, layer), metal in sorted(sheets.items()):
        foil = metal.intersection(region).difference(voids)
        for g in sh.get_parts(foil):
            if g.area > 0:
                parts.append(dict(net=net, layer=layer, geom=g))
    # Connectivity is determined on the clipped sheets before rasterisation.
    # A bore can join only its own flashed annuli, never another same-net island.
    parents = list(range(len(parts)))

    def root(i):
        while parents[i] != i:
            i = parents[i]
        return i

    walls = []
    for hole, obj, plated in holes:
        if not plated:
            continue
        contact = []
        for i, part in enumerate(parts):
            if not part["geom"].intersects(hole):
                continue
            lid = board.GetLayerID(part["layer"])
            if obj.GetNetname() != part["net"] or not obj.FlashLayer(lid):
                raise ValueError("unresolved_barrel_contact")
            if part["geom"].intersection(_shape(obj, lid, k)).area > 1e-10:
                contact.append(i)
        if not contact:
            raise ValueError("barrel_without_local_land")
        for idx in contact[1:]:
            parents[root(idx)] = root(contact[0])
        walls.append((hole, contact[0]))
    index = {v: j for j, v in enumerate(sorted({root(i) for i in parents}))}
    for i, part in enumerate(parts):
        part["port"] = index[root(i)]
    return parts, [(h, index[root(i)]) for h, i in walls], voids


def capacitance(grid, dx, dy, dz, er, air):
    """Cell-centred x,y and foil-aligned z. Zero normal flux on cut faces."""
    nz, ny, nx = grid.shape
    if not (len(dz) == len(er) == nz - 1 and len(air) == ny and np.min(dz) > 0):
        raise ValueError("invalid_field_grid")
    electrodes = int(grid.max() + 1)
    if not 2 <= electrodes <= 40 or grid.size > 40000:
        raise ValueError("field_budget_or_missing_electrodes")
    nodes = np.arange(grid.size).reshape(grid.shape)
    e = np.where(air[None, :, :], 1.0, np.asarray(er)[:, None, None])
    h = np.asarray(dz)[:, None, None]
    depth = np.zeros(grid.shape)
    depth[:-1] += e * h / 2
    depth[1:] += e * h / 2
    weights = []
    starts = []
    ends = []
    for axis, r in enumerate((dx * dy, dx / dy, dy / dx)):
        a, b = [np.take(nodes, np.arange(i, grid.shape[axis] - 1 + i), axis=axis) for i in range(2)]
        if axis == 0:
            w = e / h
        else:
            u, v = depth.ravel()[a], depth.ravel()[b]
            w = 2 * u * v / (u + v)
        starts.append(a.ravel())
        ends.append(b.ravel())
        weights.append((EPS * w * r).ravel())
    a, b, w = map(np.concatenate, (starts, ends, weights))
    lap = coo_matrix(
        (np.r_[w, w, -w, -w], (np.r_[a, b, a, b], np.r_[a, b, b, a])), shape=(grid.size, grid.size)
    ).tocsc()
    free = np.flatnonzero(grid.ravel() < 0)
    v = (grid.ravel()[:, None] == np.arange(electrodes)).astype(float)
    if not np.all(v.sum(axis=0)):
        raise ValueError("vanished_electrode")
    if len(free):
        v[free] = splu(lap[free][:, free], permc_spec="MMD_AT_PLUS_A").solve(-(lap @ v)[free])
    charge = lap @ v
    c = v.T @ charge
    if (
        not np.all(np.isfinite(c))
        or np.max(abs(c.sum(axis=1))) > 1e-8
        or np.linalg.eigvalsh(c)[0] < -1e-10
        or np.max(abs(c - c.T)) > 1e-9
        or (len(free) and np.max(np.abs(charge[free])) > 1e-9)
    ):
        raise ValueError("electrostatic_residual")
    return (c + c.T) / 2


def raster(parts, walls, voids, layers, depths, case, h):
    x0, y0, x1, y1 = case["bounds_mm"]
    nx, ny = math.ceil((x1 - x0) / h), math.ceil((y1 - y0) / h)
    eps = case["epsilon_r"]
    if len(eps) != len(layers) - 1 or any(scalar(e) < 1 for e in eps):
        raise ValueError("invalid_dielectric_stack")
    dz, er, slices = [], [], [0]
    for top, bot, e in zip(layers, layers[1:], eps):
        gap = scalar(depths[bot] - depths[top], positive=True)
        n = math.ceil(gap / h)
        if n > 100:
            raise ValueError("field_depth_budget")
        dz.extend([gap / n] * n)
        er.extend([e] * n)
        slices.append(len(dz))
    if nx < 2 or ny < 2 or (1 + len(dz)) * nx * ny > 40000:
        raise ValueError("patch_mesh_budget")
    dx, dy = (x1 - x0) / nx, (y1 - y0) / ny
    x, y = np.meshgrid(x0 + dx * (0.5 + np.arange(nx)), y0 + dy * (0.5 + np.arange(ny)))
    grid = np.full((len(dz) + 1, ny, nx), -1)

    def fix(view, mask, port):
        if not mask.any():
            raise ValueError("unresolved_subcell_metal")
        if np.any((view[..., mask] != -1) & (view[..., mask] != port)):
            raise ValueError("overlapping_field_ports")
        view[..., mask] = port

    for part in parts:
        mask = sh.intersects_xy(part["geom"], x, y)
        fix(grid[slices[layers.index(part["layer"])]], mask, part["port"])
    for hole, port in walls:
        # One cell just inside each plated wall. The bore remains dielectric.
        wall = hole.difference(hole.buffer(-min(dx, dy)))
        fix(grid, sh.intersects_xy(wall, x, y), port)
    return capacitance(grid, dx, dy, dz, er, sh.intersects_xy(voids, x, y)), grid.shape


def transfer(c, drive, ground, links, hz):
    """Clamp two ports at 1,0 V, enforce zero external current at all others."""
    w = 2j * math.pi * scalar(hz, positive=True)
    y = w * c * 1e-12
    for a, b, r, value_nh, cap in links:
        z = (
            scalar(r, positive=True)
            + w * scalar(value_nh) * 1e-9
            + 1 / (w * scalar(cap, positive=True) * 1e-12)
        )
        y[a, a] += 1 / z
        y[b, b] += 1 / z
        y[a, b] -= 1 / z
        y[b, a] -= 1 / z
    v = np.zeros(len(c), complex)
    v[drive] = 1
    free = [i for i in range(len(c)) if i not in (drive, ground)]
    if free:
        block = y[np.ix_(free, free)]
        if np.linalg.cond(block) > 1e12:
            raise ValueError("floating_network_singular")
        v[free] = np.linalg.solve(block, -y[free, drive])
    current = y @ v
    if (
        not np.isfinite(v).all()
        or current[drive].real < -1e-10
        or (free and max(abs(current[free])) > 1e-9)
    ):
        raise ValueError("network_residual")
    return dict(
        hz=hz,
        drive_admittance_ms=[float(x * 1000) for x in (current[drive].real, current[drive].imag)],
        transfer_v_per_v=[[float(t.real), float(t.imag)] for t in v],
    )


def study(native, case):
    if not case["basis"].strip() or not 1 <= len(case["frequencies_hz"]) <= 100:
        raise ValueError("patch_basis_and_frequencies_required")
    parts, walls, voids = native_parts(native, case)

    def bind(spec):
        hits = {
            p["port"]
            for p in parts
            if p["net"] == spec["net"]
            and p["layer"] == spec["layer"]
            and p["geom"].contains(sh.Point(spec["at_mm"]))
        }
        if len(hits) != 1:
            raise ValueError("patch_terminal_not_on_saved_metal")
        return hits.pop()

    anchors = {n: bind(a) for n, a in case["anchors"].items()}
    if len(set(anchors.values())) != len(anchors):
        raise ValueError("aliased_patch_terminals")
    links = [
        (anchors[m["from"]], anchors[m["to"]], m["esr_ohm"], m["mounted_nh"], m["cap_pf"])
        for m in case["mounted"]
    ]
    if any(a == b for a, b, *_ in links):
        raise ValueError("shorted_mounted_model")
    runs = []
    for divisor in (1, 2):
        c, shape = raster(
            parts,
            walls,
            voids,
            case["layers"],
            native.depths,
            case,
            scalar(case["step_mm"], positive=True) / divisor,
        )

        def scenario(elements):
            return [
                transfer(c, anchors["signal"], anchors["ground"], elements, hz)
                for hz in case["frequencies_hz"]
            ]

        runs.append(
            dict(
                shape=shape,
                c_pf=c.tolist(),
                floating=scenario([]),
                mounted=scenario(links) if links else [],
            )
        )
    a, b = runs
    mat = np.asarray(b["c_pf"])
    delta = float(np.linalg.norm(mat - a["c_pf"]) / np.linalg.norm(mat))
    error = max(
        float(np.max(np.abs(np.subtract(x["transfer_v_per_v"], y["transfer_v_per_v"]))))
        for key in ("floating", "mounted")
        for x, y in zip(a[key], b[key])
    )
    change = max(
        float(
            np.linalg.norm(np.subtract(x["drive_admittance_ms"], y["drive_admittance_ms"]))
            / max(np.linalg.norm(y["drive_admittance_ms"]), 1e-15)
        )
        for key in ("floating", "mounted")
        for x, y in zip(a[key], b[key])
    )
    ok = max(delta, change) <= scalar(
        case["relative_tolerance"], positive=True
    ) and error <= scalar(case["transfer_tolerance"], positive=True)
    return dict(
        status="sensitivity" if ok else "mesh_disagreement",
        anchors=anchors,
        ports=[
            dict(port=p["port"], layer=p["layer"], net=p["net"], area_mm2=p["geom"].area)
            for p in parts
        ],
        basis=case["basis"],
        runs=runs,
        capacitance_relative_delta=delta,
        drive_relative_delta=change,
        transfer_abs_delta=error,
        plated_walls=len(walls),
        mounted_branches=len(links),
        scope="Local electrostatic cut with insulating sides, zero-thickness foils, air bores and lumped external terminations. No propagation or whole-plane impedance.",
    )
