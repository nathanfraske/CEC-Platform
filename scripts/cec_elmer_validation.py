"""Reintegrate the saved Elmer coupon using the actual prism nodes and boundary tags."""

import json
import math
import re

import numpy as np

from cec_toolkit.paths import sha


def check_geometry(geometry):
    """Reject lost or distorted material before solving or accepting a saved TB2 deck."""

    def check_area(label, expected, actual):
        if not (
            math.isfinite(expected)
            and math.isfinite(actual)
            and expected > 0
            and abs(actual - expected) < 0.01 * expected
        ):
            raise ValueError(f"{label} mesh area outside 1% tolerance: {actual} vs {expected} mm²")

    for part in ("bore", "wall"):
        check_area(part, geometry[f"{part}_mm2"], geometry[f"meshed_{part}_mm2"])
    layers = [name for name, _ in geometry["stack_mm"] if name]
    if not layers or set(layers) != set(geometry["foils"]):
        raise ValueError("Mesh foil inventory differs from the native stack")
    for name, row in geometry["foils"].items():
        check_area(name, row["native_mm2"], row["modeled_mm2"])


def material_overlap(native, modeled):
    """Compare material at its actual location, including individual islands."""
    import shapely as sh

    if any(not g.is_valid or g.is_empty or g.area <= 0 for g in (native, modeled)):
        raise ValueError("Empty or invalid coupon material")
    missing = native.difference(modeled).area
    extra = modeled.difference(native).area
    expected = sh.get_parts(native)
    actual = sh.get_parts(modeled)
    left, right = sh.STRtree(actual).query(expected, predicate="intersects")
    common = sh.area(sh.intersection(expected[left], actual[right]))
    # A shared point or line cannot represent material in the other mesh.
    positive = common > 0
    left, right, common = left[positive], right[positive], common[positive]
    same = (
        len(expected) == len(actual) == len(common)
        and len(np.unique(left)) == len(expected)
        and len(np.unique(right)) == len(actual)
    )
    fraction = (missing + extra) / native.area
    if not math.isfinite(fraction):
        raise ValueError("Invalid coupon spatial difference")
    return dict(
        native_mm2=native.area,
        modeled_mm2=modeled.area,
        missed_mm2=missing,
        excess_mm2=extra,
        symmetric_difference_fraction=fraction,
        native_components=len(expected),
        modeled_components=len(actual),
        one_to_one_components=bool(same),
        within_spatial_screen=bool(same and fraction < 0.01),
    )


def _coverage(triangles):
    """Union prisms' planar faces without filling a removed bore or slot."""
    import shapely as sh

    if len(triangles) == 0:
        raise ValueError("Missing coupon prism material")
    pieces = sh.polygons(triangles)
    if not sh.is_valid(pieces).all() or not sh.coverage_is_valid(pieces):
        raise ValueError("Invalid or overlapping coupon prism coverage")
    # GEOS 3.13 can create a self-touch at a shared mesh vertex even for
    # conforming, nonoverlapping triangles. Retry only the overlay itself.
    try:
        region = sh.coverage_union_all(pieces)
    except sh.errors.GEOSException:
        region = None
    if region is None or not region.is_valid:
        region = sh.union_all(pieces)
    if not region.is_valid or not math.isclose(
        region.area, float(sh.area(pieces).sum()), rel_tol=1e-12, abs_tol=1e-8
    ):
        raise ValueError("Invalid or overlapping coupon prism coverage")
    return region


def spatial_check(section, rows):
    """Compare each physical slice and heat source to independent native geometry.

    rows yields the top and bottom elevations (mm), material IDs and triangle
    coordinates (mm) for each board slice. Exclude fixture bodies.
    """
    import shapely as sh

    stack, domain, void, wall, hot, native, _, _ = section
    materials = {}
    z = 0.0
    previous = None
    for i, ((key, thickness), (hi, lo, ids, triangles)) in enumerate(zip(stack, rows, strict=True)):
        if abs(hi - z) > 1e-7 or abs(lo - (z - thickness)) > 1e-7:
            raise ValueError("Elmer foil elevation differs from native stack")
        z -= thickness
        if not np.isin(ids, [1, 2, 9] if key == "F.Cu" else [1, 2]).all():
            raise ValueError("Unexpected coupon layer material")
        # The board cross-section must be carried through every layer.
        # Reuse identical triangle arrays only when the geometry itself matches.
        if previous is None:
            laminate = _coverage(triangles)
            materials["bore"] = material_overlap(void, domain.difference(laminate))
            previous = triangles
        elif not np.array_equal(previous, triangles):
            if not _coverage(triangles).equals(laminate):
                raise ValueError("Elmer board or bore geometry changed with depth")
        if key == "F.Cu":
            materials["heated_lands"] = material_overlap(
                sh.union_all(hot), _coverage(triangles[ids == 9])
            )
        if key:
            materials[key] = material_overlap(native[key], _coverage(triangles[ids >= 2]))
        else:
            materials[f"wall_{i}"] = material_overlap(wall, _coverage(triangles[ids == 2]))
    failures = [key for key, row in materials.items() if not row["within_spatial_screen"]]
    return dict(
        materials=materials,
        errors=failures,
        within_spatial_screen=not failures,
        symmetric_difference_limit_fraction=0.01,
        release_authority=False,
    )


def _read_spatial(board_path, report, xyz, elements):
    """Re-extract saved PCB metal and compare it to the actual Elmer input files."""
    import pcbnew as k
    import shapely as sh
    import cec_swig_guard
    from cec_elmer_coupon import WINDOW, section

    cec_swig_guard.pin()

    if sha(board_path) != report["board_sha256"]:
        raise ValueError("Native PCB differs from coupon")
    board = k.LoadBoard(str(board_path))
    native = section(
        board,
        board_path,
        sh.box(*WINDOW),
        report["plating_mm"],
        max(8, math.ceil(4.0 / report["planar_step_mm"])),
    )

    def layers():
        top = xyz[elements[:, 6] - 1, 2] * 1000
        bottom = xyz[elements[:, 3] - 1, 2] * 1000
        level = 0.0
        used = np.zeros(len(elements), dtype=bool)
        for _, thickness in native[0]:
            match = (abs(top - level) < 1e-7) & (abs(bottom - (level - thickness)) < 1e-7)
            if not match.any() or np.any(used & match):
                raise ValueError("Missing or duplicated Elmer board slice")
            used |= match
            yield (
                level,
                level - thickness,
                elements[match, 1],
                xyz[elements[match, 3:6] - 1, :2] * 1000,
            )
            level -= thickness
        # The fixture flange and pedestal also use copper body 2 below the
        # laminate. Separate them by elevation, never by material ID alone.
        if not np.array_equal(used, top > level + 1e-7) or np.any(
            np.isin(elements[:, 1], [1, 9]) & ~used
        ):
            raise ValueError("Unaccounted Elmer PCB material")

    result = spatial_check(native, layers())
    if sha(board_path) != report["board_sha256"]:
        raise ValueError("Native PCB changed during spatial audit")
    return result


# The board and contact study use these fixed refinements for comparability.
CASES = {
    "boss-coarse": ("with-boss", 0.85, 10.0),
    "no-boss-coarse": ("no-boss", 0.85, 10.0),
    "boss-fine": ("with-boss", 0.43, 10.0),
    "no-boss-fine": ("no-boss", 0.43, 10.0),
    "boss-5s": ("with-boss", 0.43, 5.0),
}


def compare_rises(peaks):
    """Check mesh and time refinement separately at the shared 300 s endpoint."""
    if set(peaks) != set(CASES) or not all(math.isfinite(v) and v > 0 for v in peaks.values()):
        raise ValueError("Expected five complete, positive peak rises")
    grid = {key: abs(peaks[key + "-fine"] - peaks[key + "-coarse"]) for key in ("boss", "no-boss")}
    time = abs(peaks["boss-5s"] - peaks["boss-fine"])
    return dict(
        mesh_delta_K=grid,
        timestep_delta_K=time,
        peak_rise_K=peaks,
        fine_no_boss_minus_boss_K=peaks["no-boss-fine"] - peaks["boss-fine"],
        mesh_limit_K=0.25,
        timestep_limit_K=0.01,
        sensitivity_within_limits=max(grid.values()) < 0.25 and time < 0.01,
    )


def study(out, board_id, plan_id, plating, power, *, board_path=None):
    """Read actual emitted fields. Reject swapped cases or a stale JSON result."""
    cases = {}
    for tag, (variant, step, dt) in CASES.items():
        folder = out / tag
        mesh = json.loads((folder / "mesh-report.json").read_text())
        result = json.loads((folder / "result.json").read_text())
        expected = dict(
            board_sha256=board_id,
            plan_sha256=plan_id,
            plating_mm=plating,
            input_W=power,
            variant=variant,
            planar_step_mm=step,
            time_profile=[[dt, int(300 / dt)]],
            top_to_fixed_node_path=False,
        )
        if (
            any(mesh.get(k) != v for k, v in expected.items())
            or any(result.get(k) != v for k, v in mesh.items())
            or result["result_sha256"] != sha(folder / "mesh/case.ep")
            or result["solver_log_sha256"] != sha(folder / "elmer.log")
        ):
            raise ValueError("Mismatched board, contact plan, case or field in " + tag)
        from cec_elmer_coupon import read_field

        if result["frames"] != read_field(folder, mesh["dofs"], profile=mesh["time_profile"]):
            raise ValueError("Elmer history does not match result in " + tag)
        measured = verify(folder, board_path=board_path)
        if (
            not measured["endpoint_balanced"]
            or abs(measured["residual_at_300s_W"]) >= 1e-5
            or measured["peak_rise_K"] != result["frames"][-1]["peak_rise_K"]
            or result["frames"][-1]["time_s"] != 300.0
        ):
            raise ValueError("Unverified 300 s endpoint in " + tag)
        cases[tag] = dict(
            **measured,
            report_sha256=sha(folder / "result.json"),
            field_sha256=result["result_sha256"],
        )
    sensitivity = compare_rises({k: r["peak_rise_K"] for k, r in cases.items()})
    spatial = all(r["spatial_geometry_verified"] for r in cases.values())
    return dict(
        board_sha256=board_id,
        plan_sha256=plan_id,
        plating_mm=plating,
        spatial_geometry_verified=spatial,
        local_screen_complete=spatial and sensitivity["sensitivity_within_limits"],
        input_W=power,
        cases=cases,
        **sensitivity,
        release_authority=False,
        scope="TB2 peak rise at 300 s above fixed tray and cuts. No absolute temperature.",
    )


def _reaction(xyz, temp, conductivity):
    """Conductive nodal reactions of an extruded linear triangular wedge.

    Integrate the product of the two linear axial shapes (2,1;1,2)/6,
    and the in-plane triangle mass matrix (1+identity)/12 analytically.
    """
    a = xyz[:, :3, :2]
    h = xyz[:, 3, 2] - xyz[:, 0, 2]
    if (
        not np.array_equal(a, xyz[:, 3:, :2])
        or np.any(h <= 0)
        or not np.all(xyz[:, :3, 2] == xyz[:, :1, 2])
        or not np.all(xyz[:, 3:, 2] == xyz[:, 3:4, 2])
    ):
        raise ValueError("Expected straight extruded prisms")
    edge = np.roll(a, -1, axis=1) - np.roll(a, 1, axis=1)
    double = edge[:, 0, 0] * edge[:, 1, 1] - edge[:, 0, 1] * edge[:, 1, 0]
    if np.any(double <= 0):
        raise ValueError("Degenerate or inverted prism")
    gradients = edge / double[:, None, None]
    volume = 0.5 * double * h
    in_plane = gradients @ gradients.transpose(0, 2, 1)
    u, v = temp[:, :3], temp[:, 3:]
    axial = (u - v) @ (np.ones((3, 3)) + np.eye(3)) / (12 * h[:, None] ** 2)

    def lateral(field):
        return np.einsum("nij,nj->ni", in_plane, field) / 6

    flux = np.hstack((lateral(2 * u + v) + axial, lateral(2 * v + u) - axial))
    return volume, flux * (conductivity * volume)[:, None]


def verify(out, *, board_path=None):
    report = json.loads((out / "mesh-report.json").read_text())
    check_geometry(report["geometry"])
    if any(sha(out / key) != value for key, value in report["files"].items()):
        raise ValueError("Changed solver input")
    sif = (out / "case.sif").read_text()
    materials = {
        int(i): float(k)
        for i, k in re.findall(
            r"(?ms)^Material (\d+)\n[^=]*?Density.*?Heat Conductivity = Real ([^\n]+)", sif
        )
    }
    bodies = {
        int(i): materials[int(j)]
        for i, j in re.findall(r"Target Bodies\(1\) = (\d+)\s+Equation = 1\s+Material = (\d+)", sif)
    }
    density = float(re.search(r"Volumetric Heat Source = Real (\S+)", sif).group(1))
    mesh = out / "mesh"
    nodes = np.loadtxt(mesh / "mesh.nodes")
    if not np.array_equal(nodes[:, 0], np.arange(1, len(nodes) + 1)):
        raise ValueError("Expected consecutive node IDs")
    xyz = nodes[:, 2:]
    elements = np.loadtxt(mesh / "mesh.elements", dtype=int)
    if not np.all(elements[:, 2] == 706):
        raise ValueError("Unexpected element type")
    fixed = np.zeros(len(nodes), dtype=bool)
    with (mesh / "mesh.boundary").open() as f:
        for line in f:
            row = np.fromstring(line, dtype=int, sep=" ")
            if row[1] != 1 or len(row) != row[4] % 100 + 5:
                raise ValueError("Unexpected clamp type or node count")
            fixed[row[5:] - 1] = True
    with (mesh / "case.ep").open() as f:
        if int(next(f).split()[0]) != len(nodes):
            raise ValueError("Post file node count mismatch")
        temp = None
        for line in f:
            if line.startswith("#time"):
                if float(line.split()[-1]) == 300.0:
                    temp = np.fromiter(
                        (float(next(f).split()[0]) for _ in nodes), float, count=len(nodes)
                    )
    if temp is None or not np.isfinite(temp).all() or np.max(np.abs(temp[fixed])) > 1e-6:
        raise ValueError("Missing, invalid or incorrectly clamped endpoint field")
    watts, reaction = 0.0, 0.0
    for start in range(0, len(elements), 16384):
        group = elements[start : start + 16384]
        types = group[:, 1]
        ids = group[:, 3:] - 1
        k = np.asarray([bodies[i] for i in types])
        volume, conductive = _reaction(xyz[ids], temp[ids], k)
        q = (types == 9) * density * volume
        watts += float(q.sum())
        reaction += float(((q[:, None] / 6 - conductive) * fixed[ids]).sum())
    residual = watts - reaction
    spatial = _read_spatial(board_path, report, xyz, elements) if board_path is not None else None
    return dict(
        spatial_geometry=spatial,
        spatial_geometry_verified=bool(spatial and spatial["within_spatial_screen"]),
        integrated_input_W=watts,
        clamped_loss_W=reaction,
        residual_at_300s_W=residual,
        peak_rise_K=float(temp.max()),
        minimum_rise_K=float(temp.min()),
        numerical_undershoot_K=max(0.0, -float(temp.min())),
        peak_xyz_mm=(xyz[temp.argmax()] * 1000).tolist(),
        endpoint_balanced=bool(
            math.isclose(watts, report["input_W"], abs_tol=1e-8) and abs(residual) <= 0.002 * watts
        ),
        interpretation=(
            "Endpoint balance assumes negligible storage by 300 s. Earlier times store heat. "
            "Negative rise indicates numerical undershoot in this heated coupon."
        ),
        release_authority=False,
    )
