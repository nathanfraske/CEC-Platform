"""3D patch tests, independent wall solution and exact intersection controls."""

import math
import numpy as np
import pytest
import shapely as sh
from shapely import affinity
from scipy.sparse.linalg import spsolve

from cec_thermal2d import RHO_CU, ALPHA_CU, K_CU, K_FR4, OZ_M
from cec_thermal_planes import Drill
from cec_thermal_volume import Metal, _wall, laplacian
from cec_thermal_laminate import assemble, moments
from cec_toolkit.thermal_joint_volume import _unpowered


def model(gap=0.5):
    return dict(
        domain=sh.box(0, 0, 4, 2),
        oz={"top": 1, "back": 2},
        z={"top": OZ_M / 2, "back": gap / 1000 + 2 * OZ_M},
        gaps={("top", "back"): gap},
        holes=[],
        sheets={},
    )


def metal(m, parts, *, centers=(), factor=1, wall=18, size=0.31):
    pytest.importorskip("triangle")
    return Metal(m, "P", parts, size, wall, factor, centers, [500000, 300000])


def test_clipping_integrates_each_linear_shape_function_independently():
    rng = np.random.default_rng(73)
    p = rng.uniform(-1.4, 1.4, (1024, 3, 2))
    p[:4] = [
        [[0, 0], [1, 0], [0, 1]],
        [[0, 0], [1, 1], [1, -1]],
        [[0, 0], [1, 1e-8], [0, 1e-8]],
        [[0, 1], [0, 0], [1, -1]],
    ]
    u = p[:, 1] - p[:, 0]
    v = p[:, 2] - p[:, 0]
    area = abs(u[:, 0] * v[:, 1] - u[:, 1] * v[:, 0]) / 2
    base = np.zeros((len(p), 2))
    w = moments(p, base, base + 1) * area[:, None]
    geom = sh.intersection(sh.polygons(p), sh.box(0, 0, 1, 1))
    exact = sh.area(geom)
    np.testing.assert_allclose(w.sum(axis=1), exact, rtol=1e-10, atol=1e-14)
    nz = exact > 0
    actual = np.einsum("ij,ijk->ik", w, p)
    np.testing.assert_allclose(
        actual[nz],
        sh.get_coordinates(sh.centroid(geom[nz])) * exact[nz, None],
        rtol=1e-10,
        atol=1e-14,
    )
    assert (w >= 0).all()


@pytest.mark.parametrize("degrees", [0, 22.5, 45, 90])
@pytest.mark.parametrize("factor", [1, 4])
def test_foil_linear_patch_exact_for_oblique_voltage_and_z_gradient(degrees, factor):
    m = model()
    foil = affinity.rotate(sh.box(0, 0, 4, 0.1), degrees)
    v = metal(m, [("top", foil, {}, {})], factor=factor, centers=[[2, 0.05]])
    gradient = np.array([2.1, -3.6, 4.8])
    potential = v.xyz @ gradient * 1e-3
    exact = foil.area * 1e-6 * OZ_M * float(gradient @ gradient)
    assert potential @ (v.L @ potential) == pytest.approx(exact * K_CU, rel=2e-9)
    T = 84.0
    A, _ = v.dc(np.full(v.n, T))
    assert potential @ (A @ potential) == pytest.approx(
        exact / (RHO_CU * (1 + ALPHA_CU * (T - 20))), rel=2e-9
    )
    np.testing.assert_allclose(A @ np.ones(v.n), 0, atol=2e-8)


def test_diagonal_strip_coupled_heat_and_voltage_match_analytic_fixed_point():
    # Uniform volumetric sink and full-section electrodes. Both ends
    # clamped to 20 C. No rasterized foil, no grid-orientation correction.
    m = model()
    width, length, thickness = 0.1e-3, 12e-3, OZ_M
    area = width * thickness
    sink = 0.1
    rise = []
    for degrees in [0.0, 45.0]:
        angle = np.deg2rad(degrees)
        foil = affinity.rotate(sh.box(0, 0, 12, 0.1), degrees, origin=(0, 0))
        v = metal(m, [("top", foil, {}, {})], size=0.075)
        x = v.xyz @ np.array([np.cos(angle), np.sin(angle), 0]) * 1e-3
        interior = (x > 1e-10) & (x < length - 1e-10)
        # Dual volumes come from the vertical geometric conductance.
        weights = np.zeros(v.n)
        for ids in (v.i, v.j):
            weights[ids] = v.g * thickness**2 / (2 * area)
        assert weights.sum() == pytest.approx(length)
        from scipy import sparse

        A = v.L + sparse.diags(sink * weights)
        t = np.zeros(v.n)
        for _ in range(30):
            B, _ = v.dc(t + 20)
            current = np.zeros(v.n)
            current[x > length - 1e-10] = 1.0
            current[interior] = spsolve(B[interior][:, interior], -(B @ current)[interior])
            potential = current / float(current @ (B @ current))
            # Recover production element losses for a prescribed 1 A.
            _, finish = v.dc(t + 20)
            v.terminals["ends"] = np.where(~interior)[0], None
            q = np.zeros(v.n)
            finish(potential, (B @ potential, {}), q)
            updated = t.copy()
            updated[interior] = spsolve(A[interior][:, interior], q[interior])
            if np.max(abs(updated - t)) < 1e-7:
                break
            t = updated
        else:
            pytest.fail("feedback did not converge")
        beta = sink - RHO_CU * ALPHA_CU / area
        peak = (
            RHO_CU
            / (area * beta)
            * (1 - 1 / math.cosh(length / 2 * math.sqrt(beta / (K_CU * area))))
        )
        assert t.max() == pytest.approx(peak, rel=0.002)
        rise.append(t.max())
    assert abs(rise[0] - rise[1]) < 0.01


@pytest.mark.parametrize("um", [12, 18, 25])
@pytest.mark.parametrize("factor", [1, 4])
@pytest.mark.parametrize("slot", [False, True])
def test_periodic_wall_matches_annular_resistance_and_center_temperature(um, factor, slot):
    diameter = 0.2
    length = 1.6e-3
    outline = (sh.LineString([(0, 0), (0.5, 0)]) if slot else sh.Point(0, 0)).buffer(diameter / 2)
    perimeter = math.pi * diameter + int(slot)
    h = Drill("v", "G", (0, 0), ("top", "bottom"), ("top",), outline, perimeter)
    xy = sh.get_coordinates(outline)[:-1]
    # End planes are fully contacted across the wall thickness for
    # this analytic problem. The outer rim has independent angles.
    a = np.arange(len(xy))
    b = a + len(xy)
    xyz, links, depths = _wall(
        h,
        [(0, xy, a), (length, xy[::-1], b[::-1])],
        (0, length),
        um * 1e-6,
        0.1,
        factor,
        len(xy) * 2,
    )
    points = np.vstack(
        [
            np.column_stack([xy, np.zeros(len(a))]),
            np.column_stack([xy, np.full(len(a), length * 1e3)]),
            xyz,
        ]
    )
    z = points[:, 2] * 1e-3
    i, j, g = [np.concatenate([v.ravel() for v in group]) for group in zip(*links)]
    L = laplacian(len(z), i, j, g)
    T = 20
    amps = 2.0
    rho = RHO_CU * (1 + ALPHA_CU * (T - 20))
    area = perimeter * 1e-3 * um * 1e-6
    R = rho * length / area
    potential = z / length * amps * R
    assert potential @ (L @ potential) / rho == pytest.approx(amps**2 * R, rel=1e-10)
    free = (z > 0) & (z < length - 1e-14)
    np.testing.assert_allclose((L @ potential)[free] / rho, 0, atol=1e-10)
    q = g * (potential[i] - potential[j]) ** 2 / rho
    watts = sum(np.bincount(ids, weights=q / 2, minlength=len(z)) for ids in (i, j))
    t = spsolve(L[free][:, free] * K_CU, watts[free])
    assert t.max() == pytest.approx(amps**2 * R * length / (8 * K_CU * area), rel=1e-10)
    assert len(depths) >= 17 and sum(watts) == pytest.approx(amps**2 * R)


def test_through_foil_gradient_and_distributed_gap_match_series_resistance():
    m = model()
    foil = m["domain"]
    v = metal(m, [("top", foil, {}, {})])
    A, cooling, g, cells = assemble(m, [v], [0], 0.4, 20.0, 0.0, lambda *x: None)
    area = foil.area * 1e-6
    assert g.gap_sections == [2]
    assert cooling.sum() == pytest.approx(area / (1 / 20 + (0.000125 + 2 * OZ_M) / K_FR4))
    x = v.xyz[:, 2]
    q = np.zeros(A.shape[0])
    q[v.i] = v.g * OZ_M / area
    t = spsolve(A, q)
    expected = (1 / 20 + (0.0005 + 2 * OZ_M) / K_FR4 + OZ_M / K_CU) / area
    np.testing.assert_allclose(t[: v.n][x < 1e-9], expected, rtol=1e-8)
    assert t[: v.n].max() - t[: v.n].min() == pytest.approx(OZ_M / (area * K_CU), rel=5e-7)
    assert t @ cooling == pytest.approx(1)
    m["gaps"][("top", "back")] = 0.7
    with pytest.raises(ValueError, match="volume_stack"):
        assemble(m, [v], [0], 0.4, 20.0, 0.0, print)


def test_unflashed_drill_and_same_net_gap_are_not_electrical_connections():
    m = model()
    bore = sh.Point(2, 1).buffer(0.15, quad_segs=8)
    hole = Drill("via", "P", (2, 1), ("top", "back"), ("top",), bore, math.pi * 0.3)
    m["holes"] = [hole]
    foil = m["domain"] - bore
    parts = [("top", foil, {1: "via"}, {}), ("back", foil, {1: "via"}, {})]
    with pytest.raises(ValueError, match="unflashed_port"):
        metal(m, parts)
    with pytest.raises(ValueError, match="volume_disconnected"):
        metal(m, [parts[0], ("back", foil, {}, {})])
    hole.contacts = ("top", "back")
    with pytest.raises(ValueError, match="volume_wall_ports"):
        metal(m, [parts[0]])
    full = metal(m, parts)
    assert len(full.walls) == 1
    with pytest.raises(ValueError, match="volume_disconnected"):
        metal(m, [("top", sh.box(0, 0, 1, 1), {}, {}), ("top", sh.box(1.01, 0, 2, 1), {}, {})])
    m["sheets"] = {"P": parts}
    with pytest.raises(ValueError, match="volume_foil_registration"):
        _unpowered(m, {"top": foil, "back": sh.Polygon()})


def test_finite_rim_spreading_and_hotter_wall_change_the_solved_loss():
    m = model()
    bore = sh.Point(2, 1).buffer(0.15, quad_segs=8)
    m["holes"] = [Drill("via", "P", (2, 1), ("top", "back"), ("top", "back"), bore, math.pi * 0.3)]
    foil = m["domain"] - bore
    parts = [
        ("top", foil, {1: "via"}, {"in": sh.box(0, 0, 0.1, 1)}),
        ("back", foil, {1: "via"}, {"out": sh.box(3.9, 1, 4, 2)}),
    ]
    v = metal(m, parts, factor=2, centers=[[2, 1]])
    results = []
    for hot in (20.0, 100.0):
        T = np.full(v.n, 20.0)
        T[v.foil_nodes :] = hot
        A, finish = v.dc(T)
        rhs = np.zeros(v.n)
        for sign, (i, w) in zip([1, -1], v.terminals.values()):
            np.add.at(rhs, i, sign * w / w.sum())
        potential = np.r_[0, spsolve(A[1:, 1:], rhs[1:])]
        q = np.zeros(v.n)
        row = finish(potential, (rhs, {}), q)
        assert abs(row["barrels"][0]["peak_axial_section_A"]) == pytest.approx(1)
        assert q.sum() == pytest.approx(rhs @ potential)
        # A nonzero angular voltage span at a fixed z would have been
        # removed by condensing each annulus to one potential.
        rim = v.xyz[: v.foil_nodes]
        pick = (abs(np.linalg.norm(rim[:, :2] - [2, 1], axis=1) - 0.15) < 1e-8) & (
            abs(rim[:, 2]) < 1e-8
        )
        assert np.ptp(potential[: v.foil_nodes][pick]) > 1e-6
        assert q[v.foil_nodes :].sum() > 0
        results.append(row["total_W"])
    assert results[1] > results[0]


def test_lateral_spreading_in_thick_resin_converges_to_separated_solution():
    # Insulated sides. Apply a spatial Fourier mode to the top of a
    # 1 mm dielectric, with a Robin boundary on the lower resin surface.
    # A single plane can balance perfectly while missing this mode.
    m = model(gap=1.0)
    m["domain"] = sh.box(0, 0, 4, 0.03125)
    k = 4 * math.pi / 0.004
    h = 3000.0
    H = 1 / (1 / h + 2 * OZ_M / K_FR4)
    ratio = H / (K_FR4 * k)
    exact = (1 + ratio * math.tanh(k * 0.001)) / (K_FR4 * k * (math.tanh(k * 0.001) + ratio))
    errors = []
    for n in (1, 2, 4, 8, 16, 32):
        A, _, g, cells = assemble(m, [], [], 0.015625, h, 0.0, lambda *a: None, z_pitch=1 / n)
        assert g.gap_sections == [n]
        wave = np.cos(k * np.array([g.point(int(i))[0] for i in cells]) * 1e-3)
        q = np.zeros(A.shape[0])
        q[: len(wave)] = wave * g.area
        t = spsolve(A, q)
        # From the first control volume center to the loaded surface.
        gain = wave @ t[: len(wave)] / (wave @ wave) + 0.001 / (2 * n * K_FR4)
        errors.append(abs(gain / exact - 1))
        assert np.linalg.norm(A @ t - q) < 1e-14
    assert errors[0] > 0.8 and errors[-1] < 0.002
    assert all(b < a for a, b in zip(errors, errors[1:]))
