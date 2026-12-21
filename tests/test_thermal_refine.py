"""Independent limits for element-footprint heat transfer and nested peak checks."""

import json
import math

import numpy as np
import pytest
import shapely as sh

import cec_thermal_layered as heat
import cec_thermal_phase as phase
import cec_thermal_refine as ref
from cec_thermal_planes import Drill
from test_thermal_cut_cells import specimen
from test_thermal_phase import uniform


def elements(vertices, layer=0):
    p = np.asarray(vertices, float)
    return dict(elements=p, x=p.mean(axis=1), layer=np.full(len(p), layer), walls=[])


def test_nonuniform_element_areas_with_clipping_and_layer_identity(monkeypatch):
    box = sh.box(0, 0, 2, 2)
    g = heat.Grid(box, ["A", "B"], 1)
    mesh = elements(
        [
            [(0, 0), (2, 0), (0, 2)],
            [(-3, 0), (1, 0), (-3, 4)],
            [(0.1, 1.1), (0.5, 1.1), (0.1, 1.9)],
        ],
        1,
    )
    # 1 W/mm², 2 W/mm² and a single-cell 5 W source. The second
    # centroid is outside the window. Its 0.5 mm² tip heats cell zero.
    mesh, q, wall = ref._local_losses({"N": (mesh, np.array([2.0, 16.0, 5.0]), [])}, box, [])["N"]
    watts, expected = ref._deposit(g, box, mesh, q)
    np.testing.assert_allclose(watts, [0, 0, 0, 0, 2, 0.5, 5.5, 0])
    assert expected == pytest.approx(8)
    assert len(wall) == 0
    monkeypatch.setattr(ref, "MAX_INTERSECTIONS", 1)
    with pytest.raises(ValueError, match="intersection_budget"):
        ref._deposit(g, box, mesh, q)
    monkeypatch.setattr(ref, "MAX_ELEMENTS", 2)
    with pytest.raises(ValueError, match="element_budget"):
        ref._local_losses({"N": (mesh, q, [])}, box, [])


def test_deposition_tracks_both_disconnected_rim_fragments():
    box = sh.box(0, 0, 5, 5)
    hole = Drill(
        "h",
        "N",
        (2.25, 2.25),
        ("F", "B"),
        ("F", "B"),
        sh.Point(2.25, 2.25).buffer(0.3, quad_segs=48),
        0.6 * math.pi,
    )
    H = specimen(box, [hole])
    g = H["grid"]
    mesh = elements(
        [
            [(2.001, 2.001), (2.02, 2.001), (2.001, 2.02)],
            [(2.499, 2.499), (2.48, 2.499), (2.499, 2.48)],
        ]
    )
    idx = g.planar(mesh["x"])
    assert idx[0] != idx[1]
    # Include a third element entering a cut corner from an adjacent cell.
    entering = elements([[(1.98, 2.001), (2.02, 2.001), (2.0, 2.01)]])
    watts, _ = ref._deposit(g, box, mesh, np.array([1.0, 2.0]))
    np.testing.assert_allclose(watts[idx], [1.0, 2.0])
    watts, _ = ref._deposit(g, box, entering, np.array([4.0]))
    expected = np.zeros(g.total)
    expected[idx[0]] += 2.0
    expected[43] += 2.0
    np.testing.assert_allclose(watts, expected, atol=1.0e-12)
    assert watts[44] == 0
    # A bogus element cutting through the bore must never be renormalized.
    crossing = elements([[(1.9, 2.0), (2.6, 2.0), (2.25, 2.49)]])
    with pytest.raises(ValueError, match="area_mismatch"):
        ref._deposit(g, box, crossing, np.array([4.0]))


def test_guard_reproduces_affine_fields_without_extrapolating_through_voids():
    y, x = np.indices((8, 9))
    field = np.stack([x + 2 * y, 10 + 3 * x - y]).astype(float)
    for factor in ref.FACTORS:
        for offset in phase.PHASES:
            child = ref._interpolate(field, (4, 6), 4, offset, factor).reshape(2, 4, 4)
            v, u = np.indices((4, 4))
            xx = (4 + u + offset[0] + 0.5) / factor - 0.5
            yy = (6 + v + offset[1] + 0.5) / factor - 0.5
            np.testing.assert_allclose(child, [xx + 2 * yy, 10 + 3 * xx - yy])
    field[:] = np.nan
    field[0, 0, 0] = 8
    values = ref._interpolate(field, (1, 1), 1, (0.5, 0.5), 2)
    assert values[0] == 8 and np.isnan(values[1])
    with pytest.raises(ValueError, match="outside_parent"):
        ref._interpolate(field, (0, 0), 1, (0, 0), 2)


def check(data):
    m, foils, sources, s, g, T, _, losses, _, fraction = data
    return ref.refine_peak(m, foils, sources, s, g, T, losses, fraction, lambda *args: None)


def test_all_nested_phases_conserve_uniform_plate_heat():
    pytest.importorskip("cvxopt")
    result = check(uniform())
    assert result["complete"], result
    assert [level["factor"] for level in result["levels"]] == [2, 3, 4]
    assert abs(result["finest_change_from_raw_K"]) < 1e-8
    for level in result["levels"]:
        assert level["spread_K"] < 1e-8
        assert [c["offset_cells"] for c in level["cases"]] == list(phase.PHASES)
        for case in level["cases"]:
            assert case["rise_K"] == pytest.approx(7.0)
            e = case["energy"]
            assert e["input_W"] == pytest.approx(e["faces_W"])
            assert abs(e["guard_W"]) < 1.0e-10 and abs(e["residual_W"]) < 1.0e-10
    assert abs(result["levels"][-1]["cases"][0]["centroid_control"]["change_K"]) < 1.0e-9
    json.dumps(result, allow_nan=False)


def test_local_sheet_split_counts_only_footprints_crossing_components():
    box = sh.box(0, 0, 4, 1)
    g = heat.Grid(box, ["F"], 1)
    mesh = elements(
        [
            [(1, 0), (3, 0), (1, 1)],
            [(0, 0), (2, 0), (0, 1)],
            [(2, 0), (4, 0), (4, 1)],
        ]
    )
    splits = dict(elements=0, loaded_W=0, examples=[])
    q, total = ref._deposit(
        g, box, mesh, np.array([0.2, 0.5, 0.6]), components=np.array([0, 0, 1, 1]), splits=splits
    )
    assert q.sum() == pytest.approx(total) == pytest.approx(1.3)
    assert splits["elements"] == 1 and splits["loaded_W"] == pytest.approx(0.2)


def test_centroid_control_refusal_keeps_peak_and_other_shifts(monkeypatch):
    pytest.importorskip("cvxopt")
    project = phase._project

    def refuse(*args, deposit=None):
        if deposit is None:
            raise ValueError("bad_centroid")
        return project(*args, deposit=deposit)

    monkeypatch.setattr(phase, "_project", refuse)
    result = check(uniform())
    assert not result["complete"] and "bad_centroid" in result["reason"]
    assert "centroid_control_unassessed" in result["findings"]
    assert [len(r["cases"]) for r in result["levels"]] == [4, 4, 4]
    saved = result["levels"][-1]["cases"][0]
    assert saved["rise_K"] == pytest.approx(7.0)
    assert "bad_centroid" in saved["centroid_refusal"]


def test_no_peak_claim_when_geometry_or_one_shift_is_unavailable(monkeypatch):
    args = uniform()
    args[5][0, 0, 0] = 9.0
    result = check(args)
    assert not result["complete"] and "window_at_board_edge" in result["reason"]
    original = ref._measure

    def interrupted(*args):
        if args[-3] == (0.5, 0):
            raise ValueError("missing_geometry")
        return original(*args)

    monkeypatch.setattr(ref, "_measure", interrupted)
    result = check(uniform())
    assert not result["complete"] and "missing_geometry" in result["reason"]
    assert len(result["levels"][0]["cases"]) == 1
    assert "local_refinement_unassessed" in result["findings"]


def test_large_triangles_heat_window_even_with_no_centroid_in_the_free_interior():
    pytest.importorskip("cvxopt")
    m, foils, _, scenario, g, field, power, _, _, fraction = uniform()
    tri = elements(
        [
            [(0, 0), (20, 0), (10, 10)],
            [(20, 0), (20, 20), (10, 10)],
            [(20, 20), (0, 20), (10, 10)],
            [(0, 20), (0, 0), (10, 10)],
        ]
    )
    losses = {"sheet": (tri, np.full(4, power.sum() / 4), [])}
    scenario["component_power"] = {}
    result = ref.refine_peak(m, foils, {}, scenario, g, field, losses, fraction, lambda *args: None)
    assert result["complete"], result
    for level in result["levels"]:
        width = (level["window_cells"] - 2 * ref.GUARD) * level["spacing_mm"][0]
        for case in level["cases"]:
            assert case["rise_K"] == pytest.approx(7)
            assert case["energy"]["input_W"] == pytest.approx(power.sum() * (width / 20) ** 2)
    control = result["levels"][-1]["cases"][0]["centroid_control"]
    assert control["energy"]["input_W"] == 0 and control["change_K"] < 0


def test_thermal_refinement_keeps_only_walls_in_the_window():
    box = sh.box(0, 0, 1, 1)
    drill = Drill(
        "in", "V", (0.5, 0.5), ("F", "B"), ("F", "B"), sh.Point(0.5, 0.5).buffer(0.1), 0.2 * math.pi
    )
    tri = elements([[(2, 2), (3, 2), (3, 3)]])
    tri["walls"] = [(0, 1, 0, 1, 0, 2, 2, "out"), (2, 3, 0, 1, 0, 0.5, 0.5, "in")]
    mesh, q, w = ref._local_losses({"V": (tri, np.array([1.0]), [0.7, 0.3])}, box, [drill])["V"]
    assert not len(q) and mesh["walls"] == [tri["walls"][1]]
    H = specimen(box, [drill])
    watts, _ = phase._project(H, box, {}, {}, {"V": (mesh, q, w)}, deposit=ref._deposit)
    assert watts.reshape((2, -1)).sum(axis=1) == pytest.approx([0.15, 0.15])
