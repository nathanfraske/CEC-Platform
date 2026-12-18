"""Independent thermal-grid controls for projection, guard data and origin shifts."""

import json
import math

import numpy as np
import pytest
import shapely as sh

import cec_thermal_layered as heat
import cec_thermal_phase as phase
from cec_thermal_planes import Drill


def plate():
    return dict(
        domain=sh.box(0, 0, 20, 20),
        holes=[],
        z={"top": 0.0, "back": 0.001},
        gaps={("top", "back"): 0.965},
        oz={"top": 1.0, "back": 1.0},
    )


def test_parent_frame_keeps_scan_lines_on_the_same_side_of_copper_edges():
    # Every edge lies on a quadrature ray. Recomputing fractional coordinates
    # relative to 82.6 mm used to flip the rounding direction for some rays.
    origin = (22.0, 25.0)
    spacing = (101.5 / 127, 0.8)
    offset = (87, 72)
    bands = sh.MultiPolygon([sh.box(92, 82.625 + k, 104, 82.925 + k) for k in range(14)])
    for axis in (0, 1):
        full = heat.strips(bands, origin, spacing, (127, 125), 16, axis)
        local = heat.strips(bands, origin, spacing, (19, 19), 16, axis, offset)
        for expected, cropped in zip(full, local, strict=True):
            np.testing.assert_allclose(
                cropped[2:-2, 2:-2], expected[74:89, 89:104], rtol=0, atol=1e-12
            )


def test_peak_footprint_does_not_assign_a_point_temperature_in_a_clearance():
    m = plate()
    sw = sh.box(0, 0, 0.42, 1)
    floating = sh.box(0.8, 0, 1, 1)
    m["sheets"] = {"SW": [("top", sw, {}, {})]}
    grid = heat.Grid(m["domain"], list(m["z"]), 1)
    cell = phase._footprint(m, {"top": sw.union(floating)}, grid, 0)
    assert cell["foil_fraction"] == pytest.approx(0.62)
    assert cell["loaded_sheets"]["SW"]["cell_fraction"] == pytest.approx(0.42)
    assert not cell["loaded_sheets"]["SW"]["center_in_metal"]
    assert not cell["center_in_foil"]


def uniform():
    # Uniform top heating and top-only cooling yield exactly 7 K on both foils.
    m = plate()
    foils = dict.fromkeys(m["z"], m["domain"])
    sources = {"L": ("top", m["domain"])}
    g = heat.Grid(m["domain"], list(m["z"]), 0.5)
    field = np.full((2, 40, 40), 7.0)
    field[0, 20, 20] += 1.0e-12  # choose an interior point on the flat maximum
    power = np.zeros(g.total)
    power[: g.n] = g.area * 40 * 7
    scenario = dict(t_plating_um=18, h_eff=40, component_power={"L": power.sum()})
    return m, foils, sources, scenario, g, field, power, {}, 16, 1.0


def test_clipped_land_and_half_cell_phases_preserve_uniform_plate():
    result = phase.review(*uniform())
    assert result["complete"] and result["spread_K"] < 1e-8
    assert result["replay_error_K"] < 1e-8
    assert [r["offset_cells"] for r in result["cases"]] == list(phase.PHASES)
    for r in result["cases"]:
        energy = r["energy"]
        assert energy["input_W"] == pytest.approx(21**2 * 0.5**2 * 1e-6 * 40 * 7)
        assert energy["input_W"] == pytest.approx(energy["faces_W"])
        assert abs(energy["guard_W"]) < 1e-10 and abs(energy["residual_W"]) < 1e-10
        assert not r["mixed_wall_cells"]["count"]
    json.dumps(result, allow_nan=False)


def test_void_aware_boundary_and_refusals(monkeypatch):
    data = np.array([[[np.nan, 10.0], [20.0, 30.0]]])
    assert phase._boundary(data, (0, 0), 1, (0.5, 0.5))[0] == 20
    assert np.isnan(phase._boundary(data, (0, 0), 1, (0, 0))[0])
    for failure in ("material", "power", "temperature"):
        args = uniform()
        if failure == "material":
            args[5][0, 19, 19] = np.nan
        elif failure == "power":
            args[6][20 * 40 + 20] *= 2
        else:
            args[5][0, 20, 20] += 1
        result = phase.review(*args)
        assert not result["complete"] and "grid_phase_unassessed" in result["findings"]
        assert f"phase_replay_{failure}_mismatch" in result["reason"]
    monkeypatch.setattr(phase, "MAX_CELLS", 50)
    assert "cell_budget" in phase.review(*uniform())["reason"]


def test_separate_hot_foil_and_plated_ground_share_only_a_thermal_cell():
    m = plate()
    ring = sh.Point(10.28, 10.36)
    bore = ring.buffer(0.09, quad_segs=16)
    span = tuple(m["z"])
    m["holes"] = [Drill("via-id", "GND", (10.28, 10.36), span, span, bore, math.pi * 0.18)]
    switch = sh.box(8.1, 9.72, 12.15, 10.13)
    land = ring.buffer(0.16).difference(bore)
    assert switch.distance(land) > 0.06
    foils = {"top": switch.union(land), "back": m["domain"].difference(bore)}
    H = heat.assemble(m, foils, {}, 0.5, 16, 18, lambda *a: None)
    g = H["grid"]
    scenario = dict(t_plating_um=18, h_eff=40)
    mesh = dict(x=np.array([[10.22, 10.06]]), layer=np.array([0]), walls=[])
    ground = dict(
        x=np.empty((0, 2)), layer=np.array([], int), walls=[(0, 1, 0, 1, 0, 10.28, 10.36, "via-id")]
    )
    losses = {"SW": (mesh, np.array([0.12]), []), "GND": (ground, np.array([]), [0.002])}
    power, _ = phase._project(H, m["domain"], {}, {}, losses)
    assert power[: g.n].sum() == pytest.approx(0.121)
    assert power[g.n :].sum() == pytest.approx(0.001)
    T, energy, _ = heat.solve_temperature(H, power, 40, 0.5, backend="direct")
    assert abs(energy["residual_W"]) < 1e-10
    result = phase.review(m, foils, {}, scenario, g, T.reshape(2, 40, 40), power, losses, 16, 0.5)
    assert result["complete"] and result["replay_error_K"] < 1e-6
    assert "grid_phase_temperature_change" in result["findings"]
    assert result["raw_rise_K"] == T.max() and result["spread_K"] > 1
    witness = result["cases"][0]["mixed_wall_cells"]["largest"][0]
    assert witness["sheet_net"] == "SW" and witness["wall_net"] == "GND"
    assert witness["uuid"] == "via-id" and witness["shared_cell_sheet_W"] == 0.12
    assert witness["shared_cell_wall_W"] > 0
    assert any(not case["mixed_wall_cells"]["count"] for case in result["cases"])
    json.dumps(result, allow_nan=False)


def test_cosine_plate_refines_toward_analytic_peak_and_loses_phase_sensitivity():
    # Two identical continuous sheets, insulated edges. The exact temperature
    # is 7 + u on top and 6 + u below, with zero lateral derivative at all edges.
    m = plate()
    length = 20.0
    t = 35e-6
    m["oz"] = dict.fromkeys(m["z"], t / heat.OZ_M)
    foils = dict.fromkeys(m["z"], m["domain"])
    h = 1000.0
    film = heat.K_CU * t + heat.K_FR4 * (0.001 - t) / 2
    gap = 1 / (0.000965 / heat.K_FR4 + t / heat.K_CU)
    # Integrate the manufactured source exactly in fixed 125 µm subcells.
    dx = 0.125
    x = np.arange(dx / 2, length, dx)
    xy = np.stack(np.meshgrid(x, x), axis=-1).reshape(-1, 2)
    u = -np.cos(2 * np.pi * xy / length).mean(axis=1) * np.sinc(dx / length)
    q = (film * (2 * np.pi / (length * 0.001)) ** 2 + h / 2) * u
    density = np.r_[7 * h / 2 + gap + q, 6 * h / 2 - gap + q]
    assert density.min() > 0
    mesh = dict(x=np.tile(xy, (2, 1)), layer=np.repeat([0, 1], len(xy)), walls=[])
    losses = {"source": (mesh, density * (dx * 0.001) ** 2, [])}
    errors = []
    spreads = []
    for size in (1.0, 0.5, 0.25):
        H = heat.assemble(m, foils, {}, size, 16, 18, lambda *a: None)
        g = H["grid"]
        watts, _ = phase._project(H, m["domain"], {}, {}, losses)
        t, _, _ = heat.solve_temperature(H, watts, h, 0.5, backend="direct")
        scenario = dict(t_plating_um=18, h_eff=h)
        field = t.reshape((2, *g.dims[::-1]))
        check = phase.review(m, foils, {}, scenario, g, field, watts, losses, 16, 0.5)
        assert check["complete"] and not check["findings"]
        errors.append(abs(t.max() - 8.0))
        spreads.append(check["spread_K"])
    assert errors[2] < errors[1] / 3 < errors[0] / 9
    assert spreads[2] < spreads[1] / 3 < spreads[0] / 9
    assert errors[-1] < 0.001
