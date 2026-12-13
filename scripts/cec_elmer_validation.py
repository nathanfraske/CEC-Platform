"""Reintegrate the saved Elmer coupon using the actual prism nodes and boundary tags."""

import json
import math
import re

import numpy as np

from cec_toolkit.paths import sha


def check_geometry(geometry):
    """Reject lost or distorted material before solving or accepting a saved TB2 deck."""
    def check_area(label, expected, actual):
        if not (math.isfinite(expected) and math.isfinite(actual) and expected > 0
                and abs(actual - expected) < 0.01 * expected):
            raise ValueError(f"{label} mesh area outside 1% tolerance: {actual} vs {expected} mm²")

    for part in ("bore", "wall"):
        check_area(part, geometry[f"{part}_mm2"], geometry[f"meshed_{part}_mm2"])
    layers = [name for name, _ in geometry["stack_mm"] if name]
    if not layers or set(layers) != set(geometry["foils"]):
        raise ValueError("Mesh foil inventory differs from the native stack")
    for name, row in geometry["foils"].items():
        check_area(name, row["native_mm2"], row["modeled_mm2"])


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
    grid = {key: abs(peaks[key + "-fine"] - peaks[key + "-coarse"])
            for key in ("boss", "no-boss")}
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


def study(out, board_id, plan_id, plating, power):
    """Read actual emitted fields. Reject swapped cases or a stale JSON result."""
    cases = {}
    for tag, (variant, step, dt) in CASES.items():
        folder = out / tag
        mesh = json.loads((folder / "mesh-report.json").read_text())
        result = json.loads((folder / "result.json").read_text())
        expected = dict(board_sha256=board_id, plan_sha256=plan_id, plating_mm=plating,
                        input_W=power, variant=variant, planar_step_mm=step,
                        time_profile=[[dt, int(300 / dt)]], top_to_fixed_node_path=False)
        if (any(mesh.get(k) != v for k, v in expected.items())
                or any(result.get(k) != v for k, v in mesh.items())
                or result["result_sha256"] != sha(folder / "mesh/case.ep")
                or result["solver_log_sha256"] != sha(folder / "elmer.log")):
            raise ValueError("Mismatched board, contact plan, case or field in " + tag)
        measured = verify(folder)
        if (not measured["endpoint_balanced"] or abs(measured["residual_at_300s_W"]) >= 1e-5
                or measured["peak_rise_K"] != result["frames"][-1]["peak_rise_K"]
                or result["frames"][-1]["time_s"] != 300.0):
            raise ValueError("Unverified 300 s endpoint in " + tag)
        cases[tag] = dict(**measured, report_sha256=sha(folder / "result.json"),
                          field_sha256=result["result_sha256"])
    sensitivity = compare_rises({k: r["peak_rise_K"] for k, r in cases.items()})
    return dict(board_sha256=board_id, plan_sha256=plan_id, plating_mm=plating,
                input_W=power, cases=cases, **sensitivity, release_authority=False,
                scope="TB2 peak rise at 300 s above fixed tray and cuts. No absolute temperature.")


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


def verify(out):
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
    return dict(
        integrated_input_W=watts,
        clamped_loss_W=reaction,
        residual_at_300s_W=residual,
        peak_rise_K=float(temp.max()),
        minimum_rise_K=float(temp.min()),
        peak_xyz_mm=(xyz[temp.argmax()] * 1000).tolist(),
        endpoint_balanced=bool(
            math.isclose(watts, report["input_W"], abs_tol=1e-8) and abs(residual) <= 0.002 * watts
        ),
        interpretation="Endpoint balance assumes negligible storage by 300 s. Earlier times store heat.",
        release_authority=False,
    )
