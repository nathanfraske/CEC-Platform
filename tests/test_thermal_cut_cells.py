"""Regression for wall watts trapped on pieces that miss both central strips."""

import math

import numpy as np
import pytest
import shapely as sh

import cec_thermal_layered as heat
from cec_thermal_planes import Drill


def specimen(domain, holes, sources=None):
    model = dict(
        z={"F": 0.0, "B": 0.001},
        gaps={("F", "B"): 0.965},
        holes=holes,
        domain=domain,
        oz={"F": 1.0, "B": 1.0},
    )
    foil = domain
    for h in holes:
        foil = foil.difference(h.bore)
    return heat.assemble(
        model, dict.fromkeys(model["z"], foil), sources or {}, 0.5, 32, 18, lambda *a: None
    )


def test_split_rim_preserves_each_piece_and_load_without_a_thermal_bridge():
    # The .60 mm bore cuts one .50 mm cell into four disjoint corners.
    # All four have area. No ray reaches that cell's centre.
    domain = sh.box(0, 0, 5, 5)
    bore = sh.Point(2.25, 2.25).buffer(0.3, quad_segs=48)
    plated = Drill("hole", "GND", (2.25, 2.25), ("F", "B"), ("F", "B"), bore, 0.6 * math.pi)
    corners = sh.box(2, 2, 2.5, 2.5).difference(bore)
    H = specimen(domain, [plated], {"L": ("F", corners)})
    g = H["grid"]
    info = H["cut_cells"]
    assert (info["columns"], info["pieces"]) == (1, 4)
    assert not H["mask"][44]
    assert H["area"][44] == 0
    assert H["area"].sum() * 1e6 == pytest.approx(domain.area - bore.area, abs=0.002)
    assert sum(item["area_share"] for item in info["examples"]) == pytest.approx(1)
    # A diagonal pair has no adjacent control volume in common.
    hosts = g.planar(np.array([[2.005, 2.005], [2.495, 2.495]]))
    assert hosts[0] in (34, 43) and hosts[1] in (45, 54)
    assert g.planar((2.005, 2.005)) == hosts[0]
    with pytest.raises(ValueError, match="ambiguous_thermal_fragment_deposit"):
        g.planar([[2.25, 2.25]])
    cells, shares = H["contacts"]["L"]
    assert shares == pytest.approx(np.full(4, 0.25))
    rim, weight = H["rim"]["hole"]
    assert weight.sum() == pytest.approx(1) and 44 not in rim
    assert H["mask"][cells].all() and H["mask"][rim].all()
    # A uniform plate is unchanged under redistribution of vertical area.
    watts = np.zeros(g.total)
    watts[: g.n] = H["area"] * 40 * 7
    temp, _, _ = heat.solve_temperature(H, watts, 40, 1.0, backend="direct")
    np.testing.assert_allclose(temp[H["mask"]], 7.0, atol=1e-9, rtol=0)
    # A hot barrel and land conserve terminal work without a detached spike.
    watts.fill(0.0)
    np.add.at(watts, cells, shares * 0.001)
    for offset in (0, g.n):
        np.add.at(watts, rim + offset, weight * 0.002)
    temp, energy, _ = heat.solve_temperature(H, watts, 40, 0.5, backend="direct")
    assert temp.max() < 6 and temp.max() > 5
    assert abs(energy["residual_W"]) < 1e-10 and energy["thermal_input_W"] == pytest.approx(0.005)


def test_no_invented_link_for_detached_piece_or_larger_substrate_island():
    left = sh.box(0, 0, 2, 4)
    right = sh.box(3, 0, 5, 4)
    with pytest.raises(ValueError, match="disconnected_thermal_substrate"):
        specimen(left.union(right), [])
    # A tiny free fragment has no supporting face.
    extra = sh.box(2.07, 1.08, 2.15, 1.16)
    with pytest.raises(ValueError, match="unresolved_thermal_fragment"):
        specimen(left.union(right).union(extra), [])


def test_positive_drilled_corner_between_all_rays_must_keep_its_own_heat():
    from cec_thermal_refine import _deposit

    # The remaining triangular 1 µm legs are shorter than half a ray interval.
    board = sh.box(0, 0, 5, 5)
    bore = sh.Polygon([(2.001, 2), (2.5, 2), (2.5, 2.5), (2, 2.5), (2, 2.001)])
    hole = Drill("cut", "", (2.25, 2.25), ("F", "B"), (), bore, 0)
    H = specimen(board, [hole])
    g = H["grid"]
    for axis in (0, 1):
        _, frac = heat.strips(board.difference(bore), g.frame, g.step, g.dims, 32, axis)
        assert frac[4, 4] == 0
    info = H["cut_cells"]
    assert info["recovered_columns"] == 1
    assert info["recovered_area_mm2"] == pytest.approx(5e-7)
    assert H["area"].sum() * 1e6 == pytest.approx(board.area - bore.area, abs=1e-11)
    assert not H["mask"][44] and g.cuts.assigned[44]
    vertices = np.array([[(1.999, 2), (2.001, 2), (2, 2.001)]])
    mesh = dict(elements=vertices, layer=np.array([0]), x=vertices.mean(axis=1))
    watts, total = _deposit(g, board, mesh, np.array([0.01]))
    assert total == pytest.approx(0.01) and watts.sum() == pytest.approx(0.01)
    host = g.cuts.groups[44][0][0]
    assert host in (34, 43)
    assert watts[host] >= 0.005 - 1e-12 and not watts[~H["mask"]].any()
    # A full void sharing an edge with material stays a void.
    full = sh.box(2, 2, 2.5, 2.5)
    empty = specimen(board, [Drill("full", "", (2.25, 2.25), ("F", "B"), (), full, 0)])
    assert empty["cut_cells"]["recovered_columns"] == 0 and not empty["mask"][44]


def test_unsampled_detached_corner_cannot_borrow_the_nearest_host():
    shell = sh.box(0, 0, 5, 5).difference(sh.box(1, 1, 4, 4))
    island = sh.box(2.001, 2.001, 2.002, 2.002)
    with pytest.raises(ValueError, match="unresolved_thermal_fragment"):
        specimen(shell.union(island), [])


def test_wall_on_exact_cell_line_uses_material_side_and_refuses_missing_support():
    # A square slot here makes the half-open indexing issue exact on all four sides.
    bore = sh.box(1, 1, 3, 3)
    hole = Drill("slot", "N", (2, 2), ("F", "B"), ("F", "B"), bore, 8)
    g = heat.Grid(sh.box(0, 0, 4, 4), ["F", "B"], 1)
    mask = np.ones(g.n, bool)
    mask[[5, 6, 9, 10]] = False
    cells, weight = heat.rim_cells(g, hole, mask)
    assert list(cells) == [1, 2, 4, 7, 8, 11, 13, 14]
    assert weight == pytest.approx(np.full(8, 0.125))
    mask[1] = False
    with pytest.raises(ValueError, match="unresolved_thermal_wall:slot"):
        heat.rim_cells(g, hole, mask)
