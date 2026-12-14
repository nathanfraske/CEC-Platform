"""Regenerate the local ATX TB2 Elmer sensitivity from a native PCB and contact plan.

Extrude one noded planar subdivision through all layers. Every drill, barrel,
saved copper component and contact contributes a boundary to the subdivision.
Inputs must match the board used for the contact measurements.
"""

import argparse
from collections import Counter
import json
import math
from pathlib import Path
import re
import subprocess

import numpy as np
import shapely as sh

from cec_toolkit.paths import sha

WINDOW = (32.0, 4.4, 46.0, 20.4)


def section(board, path, region, plating, detail):
    import pcbnew as k
    from cec_assembly_envelope import polygon_from_native
    from cec_hf_channel import board_stack
    from cec_thermal_faces import conductors
    from cec_toolkit.junction_repair import copper_shape

    outline = k.SHAPE_POLY_SET()
    if not board.GetBoardPolygonOutlines(outline, False):
        raise ValueError("Closed Edge.Cuts required")
    domain = polygon_from_native(outline).intersection(region)
    layers = {layer: k.LayerName(layer) for layer in board.GetEnabledLayers().CuStack()}
    stack = [
        (r["layer"] if r["type"] == "copper" else None, sum(p["thickness"] for p in r["sublayers"]))
        for r in board_stack(path)
        if r["type"] in ("copper", "prepreg", "core")
    ]
    if [key for key, _ in stack if key] != list(layers.values()) or any(t <= 0 for _, t in stack):
        raise ValueError("Native physical stack required for each enabled foil")
    items = [*board.GetPads(), *board.GetTracks()]
    nets = {t.GetNetname() for t in [*items, *board.Zones()]}
    sheets = conductors(board, layers, nets, True, lambda: None, region=region)
    holes, barrels = [], []
    for item in items:
        if isinstance(item, k.PCB_VIA):
            center = sh.Point(item.GetPosition().x / 1e6, item.GetPosition().y / 1e6)
            radius = item.GetDrillValue() / 2e6
            if center.distance(region) > radius + plating:
                continue
            if item.TopLayer() != k.F_Cu or item.BottomLayer() != k.B_Cu:
                raise ValueError("Blind and buried drills require depth-specific extraction")
            # The wall cross-section is the outer annulus around the finished bore.
            drill = center.buffer(radius, quad_segs=detail)
            plated = True
        elif isinstance(item, k.PAD) and item.HasHole():
            hole = k.SHAPE_POLY_SET()
            if not item.TransformHoleToPolygon(hole, 0, 1500, k.ERROR_INSIDE):
                raise ValueError("Unable to polygonize terminal hole")
            drill = polygon_from_native(hole)
            if drill.distance(region) > plating:
                continue
            plated = item.GetAttribute() == k.PAD_ATTRIB_PTH
        else:
            continue
        holes.append(drill)
        if plated:
            barrels.append(drill.buffer(plating, join_style="mitre").difference(drill))
    void = sh.union_all(holes).intersection(domain)
    wall = sh.union_all(barrels).intersection(domain).difference(void)
    land = board.FindFootprintByReference("TB2")
    if land is None or len(list(land.Pads())) != 4:
        raise ValueError("Expected four heated TB2 lands in this coupon")
    hot = [copper_shape(p, k.F_Cu, k).intersection(domain).difference(void) for p in land.Pads()]
    native, positive = {}, {}
    for layer in layers.values():
        raw = sh.union_all(
            [
                shape.intersection(domain)
                for (net, name), shape in sheets.items()
                if name == layer and shape.intersects(domain)
            ]
        )
        native[layer] = raw.union(wall).difference(void)
        positive[layer] = raw.simplify(0.04 / min(detail, 8))
    # Split on independent foil outlines before removing bores, so drill
    # contours are only polygonized once across all z slices.
    return stack, domain, void, wall, hot, native, positive, len(holes)


def triangulate(boundaries, region, step):
    xmin, ymin, xmax, ymax = region.bounds
    # Resolve both barrel boundaries on the same quarter-micrometre grid.
    segments = [g.boundary for g in boundaries if not g.is_empty]
    for x in np.arange(xmin + step, xmax - 0.01, step):
        segments.append(sh.LineString([(x, ymin), (x, ymax)]))
    for y in np.arange(ymin + step, ymax - 0.01, step):
        segments.append(sh.LineString([(xmin, y), (xmax, y)]))
    linework = sh.union_all(segments, grid_size=0.00025)
    faces = sh.get_parts(sh.polygonize(sh.get_parts(linework)))
    triangles = sh.get_parts(sh.constrained_delaunay_triangles(faces))
    triangles = sh.orient_polygons(triangles)
    areas = sh.area(triangles)
    if not math.isclose(sum(areas), region.area, abs_tol=1.0e-6) or np.any(areas <= 0):
        raise ValueError("Nonconforming planar mesh")
    coords = sh.get_coordinates(triangles).reshape(-1, 4, 2)[:, :3]
    xy, ids = np.unique(coords.reshape(-1, 2), axis=0, return_inverse=True)
    return xy, ids.reshape(-1, 3), coords.mean(axis=1), areas


def geometry(path, plan, step, plating, variant):
    import pcbnew as k
    import cec_swig_guard

    cec_swig_guard.pin()
    report = json.loads(plan.read_text())
    if report["board_sha256"] != sha(path):
        raise ValueError("Contact plan belongs to different native copper")
    board = k.LoadBoard(str(path))
    roi = sh.box(*WINDOW)
    stack, domain, void, wall, hot, native, positive, count = section(
        board, path, roi, plating, max(8, math.ceil(4.0 / step))
    )
    zones = report["stack_boxes"]
    blocks = {name: sh.box(*zones[name]["xyxy_mm"]) for name in REQUIRED}
    boundaries = [
        roi,
        domain,
        void,
        wall,
        *positive.values(),
        *blocks.values(),
        *(p.simplify(0.005) for p in hot),
    ]
    xy, triples, centers, area = triangulate(boundaries, roi, step)

    def inside(g):
        sh.prepare(g)
        return sh.contains_xy(g, *centers.T)

    holes = inside(void)
    laminate = inside(domain) & ~holes
    barrel = inside(wall) & laminate
    lands = [inside(g) & laminate for g in hot]
    heated = np.logical_or.reduce(lands)
    bodies, z, audit = [], 0.0, {}
    for key, thickness in stack:
        layer = np.where(laminate, 1, 0)
        layer[barrel] = 2
        if key:
            metal = inside(native[key]) & laminate
            layer[metal] = 2
            if key == "F.Cu":
                layer[heated] = 9
            expected, present = inside(native[key]), layer >= 2
            audit[key] = dict(
                native_mm2=native[key].area,
                modeled_mm2=area[present].sum(),
                missed_centroid_mm2=area[expected & ~present].sum(),
                excess_centroid_mm2=area[present & ~expected].sum(),
            )
        bodies.append((z - thickness, z, layer, True))
        z -= thickness
    if abs(z + 1.599) > 0.005:
        raise ValueError("Native board no longer fits the registered contact stack")
    if variant == "with-boss":
        for name, box in blocks.items():
            lo, hi = zones[name]["z_mm"]
            if name == REQUIRED[-1]:
                hi = z - 0.020
                bodies.append((hi, z, np.where(inside(box), 8, 0), False))
            if hi <= lo or not inside(box).any():
                raise ValueError("Empty or inverted contact layer")
            bodies.append((lo, hi, np.where(inside(box), BLOCK_MAT[name], 0), False))
    bodies.append((-6.2, -5.0, np.full(len(area), 3), False))
    measures = dict(
        foils=audit,
        drill_count=count,
        bore_mm2=void.area,
        meshed_bore_mm2=area[holes].sum(),
        wall_mm2=wall.area,
        meshed_wall_mm2=area[barrel].sum(),
        heat_land_mm2=[area[q].sum() for q in lands],
        stack_mm=stack,
        contact_mm2={name: area[inside(box)].sum() for name, box in blocks.items()},
    )
    if not all(measures["heat_land_mm2"]) or not barrel.any():
        raise ValueError("Lost a heat source or conductive barrel")
    from cec_elmer_validation import check_geometry, spatial_check

    check_geometry(measures)
    measures["spatial_geometry"] = spatial_check(
        (stack, domain, void, wall, hot, native, positive, count),
        ((hi, lo, layer[layer > 0], xy[triples[layer > 0]]) for lo, hi, layer, pcb in bodies if pcb),
    )
    return xy, triples, area, bodies, measures


# Fixed step keeps the linear transient matrix invariant for factor reuse.
# Compare the 300 s response only against variable-step archived calculations.
PROFILE = [(10.0, 30)]
REQUIRED = (
    "floor bond",
    "copper shell flange",
    "copper pedestal",
    "thin compliant pedestal bond",
    "dense alumina sleeve sole",
    "compressed dielectric gap filler",
)
MAT = {
    1: ("FR4 dielectric", 1850.0, 1000.0, 0.32),
    2: ("copper", 8960.0, 385.0, 370.0),
    3: ("aluminum tray", 2700.0, 900.0, 167.0),
    4: ("tray bond", 1800.0, 1200.0, 2.0),
    5: ("upper shoe bond", 1800.0, 1200.0, 3.0),
    6: ("alumina", 3750.0, 850.0, 24.0),
    7: ("TIM", 1800.0, 1200.0, 3.0),
    8: ("soldermask sensitivity", 1400.0, 1000.0, 0.20),
    9: ("heated TB2 land copper", 8960.0, 385.0, 370.0),
}
BLOCK_MAT = dict(zip(REQUIRED, [4, 2, 2, 5, 6, 7]))
COUPON_POWER_W = 0.4


def host_sif(meshdir, names):
    return (
        f'''Header
  CHECK KEYWORDS Warn
  Mesh DB "." "{meshdir}"
End
Simulation
  Coordinate System = Cartesian 3D
  Simulation Type = Transient
  Timestepping Method = BDF
  BDF Order = 1
  Timestep intervals(1) = {" ".join(str(n) for _, n in PROFILE)}
  Timestep sizes(1) = {" ".join(str(t) for t, _ in PROFILE)}
  Output Intervals(1) = 2
  Output File = "case.result"
  Post File = "case.ep"
  Max Output Level = 4
End
Solver 1
  Equation = Heat Equation
  Procedure = "HeatSolve" "HeatSolver"
  Variable = Temperature
  Variable DOFs = 1
  Linear System Solver = Direct
  Linear System Direct Method = UMFPACK
  Linear System Refactorize = Logical False
  Linear System Free Factorization = Logical False
  Steady State Convergence Tolerance = 1.0e-9
  Nonlinear System Max Iterations = 1
End
Equation 1
  Active Solvers(1) = 1
End
Initial Condition 1
  Temperature = 0.0
End
Boundary Condition 1
  Target Boundaries(1) = 1
  Temperature = 0.0
End
'''
        + names
    )


def write_sif(out, mats, heat):
    groups = []
    for j, i in enumerate(mats, 1):
        n, rho, cp, K = MAT[i]
        groups.append(
            f'Body {j}\n  Name = "{n}"\n  Target Bodies(1) = {i}\n  Equation = 1\n  Material = {j}\n  Initial Condition = 1'
            + ("\n  Body Force = 1" if i == 9 else "")
            + "\nEnd\n"
        )
        groups.append(
            f"Material {j}\n  Density = Real {rho}\n  Heat Capacity = Real {cp}\n  Heat Conductivity = Real {K}\nEnd\n"
        )
    groups.append(f"Body Force 1\n  Volumetric Heat Source = Real {heat}\nEnd\n")
    (out / "case.sif").write_text(host_sif("mesh", "\n".join(groups)))


def _fixed_edges(xy, triples):
    x, y = xy.T
    left, _, right, far = WINDOW
    for a, b in ((0, 1), (1, 2), (2, 0)):
        i, j = triples[:, a], triples[:, b]
        fixed = (
            ((x[i] == left) & (x[j] == left))
            | ((x[i] == right) & (x[j] == right))
            | ((y[i] == far) & (y[j] == far))
        )
        yield a, b, fixed


def _check_path(xy, triples, first):
    """Conservative check including single shared finite-element nodes."""
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components

    copper = triples[first >= 2]
    a, b, c = copper.T
    graph = coo_matrix((np.ones(2 * len(a)), (np.r_[a, b], np.r_[b, c])), shape=(len(xy), len(xy)))
    _, labels = connected_components(graph, directed=False)
    fixed = np.logical_or.reduce([f for _, _, f in _fixed_edges(xy, triples)])
    hits = np.intersect1d(labels[triples[first == 9]], labels[triples[fixed]])
    if len(hits):
        raise ValueError("Heated top copper reaches a clamped cut. Inspect geometry before solving.")


def export(out, mesh, power):
    xy, triangles, area, bodies, measures = mesh
    _check_path(xy, triangles, bodies[0][2])
    folder = out / "mesh"
    folder.mkdir(parents=True)
    source_volume = sum(
        float(area[layer == 9].sum()) * (hi - lo) * 1e-9 for lo, hi, layer, _ in bodies
    )
    density = power / source_volume
    nodes, counts = {}, Counter()

    def node(z, index):
        coord = (round(z, 8), int(index))
        return nodes.setdefault(coord, len(nodes) + 1)

    materials = set()
    with (
        (folder / "mesh.elements").open("w") as elements,
        (folder / "mesh.boundary").open("w") as boundary,
    ):
        for lo, hi, layer, pcb in bodies:
            use = np.flatnonzero(layer)
            materials.update(map(int, np.unique(layer[use])))
            ids = np.zeros(len(layer), dtype=int)
            ids[use] = np.arange(1, len(use) + 1) + counts[706]
            counts[706] += len(use)
            mapped = {}
            for height in (lo, hi):
                local = np.zeros(len(xy), dtype=int)
                for i in np.unique(triangles[use]):
                    local[i] = node(height, i)
                mapped[height] = local[triangles]
            bottom, top = mapped[lo], mapped[hi]
            np.savetxt(
                elements,
                np.column_stack(
                    (ids[use], layer[use], np.full(len(use), 706), bottom[use], top[use])
                ),
                fmt="%d",
            )

            def faces(kind, cells, vertices):
                if not len(cells):
                    return
                labels = np.arange(1, len(cells) + 1) + counts[303] + counts[404]
                counts[kind] += len(cells)
                ones = np.ones(len(cells), int)
                np.savetxt(
                    boundary,
                    np.column_stack(
                        (labels, ones, ids[cells], 0 * ones, kind * ones, vertices[cells])
                    ),
                    fmt="%d",
                )

            if pcb:
                for a, b, fixed in _fixed_edges(xy, triangles):
                    faces(
                        404,
                        np.flatnonzero(fixed & (layer > 0)),
                        np.column_stack((bottom[:, a], bottom[:, b], top[:, b], top[:, a])),
                    )
            elif lo == -6.2:
                faces(303, use, bottom[:, ::-1])
    with (folder / "mesh.nodes").open("w") as f:
        for (z, i), idx in nodes.items():
            x, y = xy[i]
            f.write(f"{idx} -1 {x * 0.001:.12g} {y * 0.001:.12g} {z * 0.001:.12g}\n")
    header = f"{len(nodes)} {counts[706]} {counts[303] + counts[404]}\n3\n"
    (folder / "mesh.header").write_text(
        header + "".join(f"{k} {counts[k]}\n" for k in (303, 404, 706))
    )
    write_sif(out, sorted(materials), density)
    return dict(
        dofs=len(nodes),
        elements=dict(counts),
        input_W=power,
        source_volume_m3=source_volume,
        density_W_m3=density,
        geometry=measures,
        top_to_fixed_node_path=False,
    )


def read_field(out, expected, *, profile=None):
    log = (out / "elmer.log").read_text(errors="replace")
    if (
        "ALL DONE" not in log
        or "NOT CONVERGED" in log.upper()
        or re.search(r"(?i)failed to converge|divergence|fatal error", log)
    ):
        raise ValueError("Elmer convergence or completion evidence missing")
    frames = []
    with (out / "mesh/case.ep").open() as f:
        count = int(next(f).split()[0])
        if count != expected:
            raise ValueError("Elmer node count mismatch")
        for line in f:
            if line.startswith("#time"):
                time = float(line.split()[-1])
                temp = np.fromiter(
                    (float(next(f).split()[0]) for _ in range(count)), float, count=count
                )
                if not np.isfinite(temp).all():
                    raise ValueError("Nonfinite nodal temperature")
                frames.append(
                    dict(
                        time_s=time,
                        peak_rise_K=float(temp.max()),
                        low_rise_K=float(temp.min()),
                        peak_node=int(np.argmax(temp)) + 1,
                    )
                )
    # Elmer writes the first step, then every second step and the endpoint.
    # A duplicated intermediate time cannot replace a missing observation.
    profile = PROFILE if profile is None else profile
    if len(profile) != 1:
        raise ValueError("Expected one fixed-step Elmer profile")
    dt, count = profile[0]
    times = [i * dt for i in range(1, count + 1, 2)]
    if count % 2 == 0:
        times.append(count * dt)
    if not times or times[-1] != 300.0 or [r["time_s"] for r in frames] != times:
        raise ValueError("Transient field history is incomplete or out of order")
    return frames


def main():
    global PROFILE
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("board", type=Path)
    parser.add_argument("contact_plan", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--variant", choices=("with-boss", "no-boss", "compare"), required=True)
    parser.add_argument("--verify-existing", action="store_true",
                        help="Recheck a saved five-case comparison without writing to it")
    parser.add_argument("--step", type=float, default=0.85)
    parser.add_argument("--plating-mm", type=float, required=True)
    parser.add_argument("--power-w", type=float, default=COUPON_POWER_W)
    parser.add_argument("--time-step", type=float, default=10.0, choices=(1.0, 2.5, 5.0, 10.0))
    parser.add_argument("--solve", action="store_true")
    args = parser.parse_args()
    if any(not math.isfinite(v) or v <= 0 for v in (args.step, args.plating_mm, args.power_w)):
        parser.error("positive pitch, plating and power required")
    PROFILE = [(args.time_step, round(300.0 / args.time_step))]
    out = args.output.resolve()
    board_id, plan_id = sha(args.board), sha(args.contact_plan)
    if args.variant == "compare":
        import sys
        from cec_elmer_validation import CASES, study

        if args.solve == args.verify_existing or args.step != 0.85 or args.time_step != 10.0:
            parser.error("compare requires --solve or --verify-existing and uses fixed refinements")
        if args.solve:
            out.mkdir(parents=True, exist_ok=False)
            for tag, (variant, step, dt) in CASES.items():
                subprocess.run([
                    sys.executable, str(Path(__file__).resolve()), str(args.board),
                    str(args.contact_plan), str(out / tag), "--variant", variant,
                    "--step", str(step), "--time-step", str(dt), "--power-w", str(args.power_w),
                    "--plating-mm", str(args.plating_mm), "--solve",
                ], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        comparison = study(out, board_id, plan_id, args.plating_mm, args.power_w, board_path=args.board)
        if (board_id, plan_id) != (sha(args.board), sha(args.contact_plan)):
            raise ValueError("Native inputs changed during comparison")
        text = json.dumps(comparison, indent=2, allow_nan=False)
        if args.solve:
            (out / "comparison.json").write_text(text + "\n")
        print(text)
        return
    if args.verify_existing:
        parser.error("--verify-existing requires --variant compare")
    out.mkdir(parents=True, exist_ok=False)
    fields = geometry(args.board, args.contact_plan, args.step, args.plating_mm, args.variant)
    report = export(out, fields, args.power_w)
    if (board_id, plan_id) != (sha(args.board), sha(args.contact_plan)):
        raise ValueError("Board or contact geometry changed during meshing")
    report.update(
        board_sha256=board_id,
        plan_sha256=plan_id,
        variant=args.variant,
        plating_mm=args.plating_mm,
        planar_step_mm=args.step,
        time_profile=PROFILE,
        files={
            str(p.relative_to(out)): sha(p)
            for p in [out / "case.sif", *(out / "mesh").glob("mesh.*")]
        },
        scope="Imposed TB2 land loss, local rise above fixed cuts and tray. No absolute temperature.",
        release_authority=False,
    )
    (out / "mesh-report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(out, report["dofs"], "nodes", flush=True)
    if args.solve:
        with (out / "elmer.log").open("w") as f:
            subprocess.run(
                ["ElmerSolver", "case.sif"], cwd=out, stdout=f, stderr=subprocess.STDOUT,
                check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        frames = read_field(out, report["dofs"])
        from cec_elmer_validation import verify

        endpoint = verify(out, board_path=args.board)
        report.update(
            endpoint=endpoint,
            frames=frames,
            result_sha256=sha(out / "mesh/case.ep"),
            solver_log_sha256=sha(out / "elmer.log"),
        )
        (out / "result.json").write_text(json.dumps(report, indent=2) + "\n")
        if not endpoint["endpoint_balanced"]:
            raise ValueError("Unbalanced endpoint, review stored energy and boundaries")
        print(frames[-1])


if __name__ == "__main__":
    main()
