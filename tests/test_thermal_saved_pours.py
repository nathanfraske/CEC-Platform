"""Independent controls for saved copper, electrical losses and lateral heat flow."""

import numpy as np
import pcbnew as k
import pytest
import shapely as sh

import cec_thermal2d as th
from cec_filled_geometry import InvalidNativeFill, polygons
from cec_hf_channel import FilledPlane
from cec_thermal_faces import conductors, face_widths, heat_links


def _saved(outlines):
    board = k.BOARD()
    net = k.NETINFO_ITEM(board, "SUPPLY")
    board.Add(net)
    zone = k.ZONE(board)
    zone.SetLayer(k.F_Cu)
    zone.SetNet(net)
    board.Add(zone)
    poly = k.SHAPE_POLY_SET()
    for chain in outlines:
        i = poly.NewOutline()
        for x, y in chain:
            poly.Append(x, y, i)
    zone.SetFilledPolysList(k.F_Cu, poly)
    zone.SetIsFilled(True)
    zone.SetNeedRefill(False)
    return board, zone


def _mm(chain):
    return [(round(x * 1e6), round(y * 1e6)) for x, y in chain]


def _no_unfracture(*args, **kwargs):
    raise AssertionError("native normalization on saved copper")


def test_touching_nm_islands_survive_without_native_normalization(monkeypatch):
    # Two members of the 17-outline 10.0.8 crash set. The shared vertex
    # belongs to independent outlines. Their areas are just 1 and 4 nm².
    raw = [
        [(35751142, 27195812), (35751140, 27195812), (35751138, 27195811)],
        [(35751138, 27195811), (35751134, 27195811), (35751129, 27195809)],
    ]
    board, z = _saved(raw)
    monkeypatch.setattr(k.SHAPE_POLY_SET, "Unfracture", _no_unfracture)
    for _ in range(2):
        r = th._zone_polys(board, {k.F_Cu: "F.Cu"})["SUPPLY", "F.Cu"]
        assert [p.area * 1e12 for p in r] == pytest.approx([1, 4], abs=1e-5)
        ref = FilledPlane(board, "F.Cu", "SUPPLY", k)
        assert len(ref.islands) == 2
        assert z.GetFilledPolysList(k.F_Cu).OutlineCount() == 2


@pytest.mark.parametrize("reverse", [False, True])
def test_bridge_void_and_independent_island_agree_across_readers(monkeypatch, reverse):
    # Two-edge bridge. Hole and shell have opposite winding.
    chain = _mm(
        [
            (0, 0),
            (6, 0),
            (6, 4),
            (0, 4),
            (0, 2),
            (1, 2),
            (2, 2),
            (2, 3),
            (4, 3),
            (4, 1),
            (2, 1),
            (2, 2),
            (1, 2),
            (0, 2),
        ]
    )
    island = _mm([(2.5, 1.5), (3.5, 1.5), (3.5, 2.5), (2.5, 2.5)])
    board, z = _saved([island, chain[::-1] if reverse else chain])
    monkeypatch.setattr(k.SHAPE_POLY_SET, "Unfracture", _no_unfracture)
    poly = z.GetFilledPolysList(k.F_Cu)
    assert poly.HoleCount(1) == 0
    ref = FilledPlane(board, "F.Cu", "SUPPLY", k)
    assert ref.missing(sh.LineString([(0, 2), (6, 2)])) == [(2, 2.5), (3.5, 4)]
    material = conductors(board, {k.F_Cu: "F.Cu"}, {"SUPPLY"}, True, lambda: None)["SUPPLY", "F.Cu"]
    assert material.area == pytest.approx(21)
    grid = th.Grid(0, 0, 6, 4, 0.25)
    layers = th._zone_polys(board, {k.F_Cu: "F.Cu"})
    mask = th._rasterize_polys(layers["SUPPLY", "F.Cu"], grid)
    x, y = np.meshgrid(grid.xc, grid.yc)
    exact = (abs(x - 3) > 1) | (abs(y - 2) > 1) | ((abs(x - 3) < 0.5) & (abs(y - 2) < 0.5))
    np.testing.assert_array_equal(mask, exact)
    np.testing.assert_array_equal(sh.contains_xy(material, x, y), exact)
    assert poly.HoleCount(1) == 0 and poly.COutline(1).PointCount() == len(chain)


@pytest.mark.parametrize(
    "chain",
    [
        [(0, 0), (6, 0), (6, 4), (0, 4), (0, 2), (1, 2), (0, 2)],  # dangling spur
        [
            (0, 0),
            (6, 0),
            (6, 4),
            (0, 4),
            (0, 2),
            (2, 2),
            (2, 1),
            (4, 1),
            (4, 3),
            (2, 3),
            (2, 2),
            (0, 2),
        ],  # wrong winding
        [(0, 0), (6, 0), (6, 4), (0, 4), (0, 2), (2, 2), (2, 1), (0, 2)],  # pinch
        [(0, 0), (6, 4), (6, 0), (0, 4)],  # crossing
    ],
)
def test_malformed_copper_is_never_painted(chain):
    board, z = _saved([_mm(chain)])
    with pytest.raises(InvalidNativeFill) as error:
        th._zone_polys(board, {k.F_Cu: "F.Cu"})
    assert error.value.finding["zone_uuids"] == [z.m_Uuid.AsString()]
    assert not th._zone_polys(board, {k.F_Cu: "F.Cu"}, nets={"OTHER"})
    with pytest.raises(InvalidNativeFill):
        FilledPlane(board, "F.Cu", "SUPPLY", k)
    with pytest.raises(InvalidNativeFill):
        conductors(board, {k.F_Cu: "F.Cu"}, {"SUPPLY"}, True, lambda: None)
    # A disjoint local extraction may proceed, never one through the defect.
    poly = z.GetFilledPolysList(k.F_Cu)
    assert not list(polygons(z, "F.Cu", poly, sh.box(9, 9, 10, 10)))
    with pytest.raises(InvalidNativeFill):
        list(polygons(z, "F.Cu", poly, sh.box(1, 1, 2, 2)))


def _links(metals, grid, **kw):
    return heat_links(metals, grid, {"F": 0.01, "B": 0.02}, th._rasterize_polys, lambda: None, **kw)


@pytest.mark.parametrize("kind", ["slot", "net", "foil", "cutout", "bore", "solid"])
def test_heat_conservation_against_independent_four_node_network(kind):
    # The two rows are identical. Symmetry reduces the eight cells to
    # a one-dimensional four-node thermal ladder with no transverse flux.
    g = th.Grid(0, 0, 4, 2, 1)
    full = sh.box(0, 0, 4, 2)
    gap = sh.box(1.95, -1, 2.05, 3)
    opts = {}
    metals = {("P", "F"): full}
    if kind == "slot":
        metals["P", "F"] = full.difference(gap)
    if kind == "cutout":
        opts["domain"] = full.difference(gap)
    if kind == "bore":
        opts["voids"] = {"F": [gap]}
    if kind in ("net", "foil"):
        metals = {
            ("P", "F"): sh.box(0, 0, 1.95, 2),
            (("Q", "F") if kind == "net" else ("P", "B")): sh.box(2.05, 0, 4, 2),
        }
    links, audit = _links(metals, g, **opts)
    if kind in ("slot", "cutout", "bore"):
        assert audit["blocked_links"] == 2
    base = np.full((2, 4), 0.001)
    heat = np.zeros((2, 4))
    heat[:, 0] = 0.002 / g.cell_area_m2
    actual = th._thermal_solve(
        base, heat, g, 20, h_eff=1000, nonlinear=False, backend="cpu", copper_links=links
    )
    conductance = [0.011, 0.011 if kind == "solid" else 0.001, 0.021 if kind == "foil" else 0.011]
    incidence = np.diff(np.eye(4), axis=0)
    matrix = incidence.T @ np.diag(conductance) @ incidence + np.eye(4) * 0.001
    expected = np.linalg.solve(matrix, [0.002, 0, 0, 0])
    np.testing.assert_allclose(actual - 20, np.tile(expected, (2, 1)), atol=1e-8)
    assert (actual - 20).sum() * 0.001 == pytest.approx(0.004)
    assert links[0, 3] == links[0, 7] == 0


def test_wall_cell_has_only_its_supported_faces_even_when_center_is_drilled():
    grid = th.Grid(0, 0, 3, 2, 1)
    sheet = {("P", "F"): sh.box(0, 0, 3, 2)}
    # The center of cell 1 is in a slot. Half the common face with the
    # next row still has copper, and the remaining foil wraps around the tip.
    links, audit = _links(sheet, grid, voids={"F": [sh.box(1.25, 0.25, 1.75, 1.25)]})
    assert audit["drill_rim_cells"] == 1 and audit["split_cells"] == 0
    assert links[1, 1] == pytest.approx(0.005)
    # A completely drilled cell cannot couple to either neighbor.
    links, _ = _links(sheet, grid, voids={"F": [sh.box(0.95, -0.1, 2.05, 2.1)]})
    assert links[0, 0] == links[0, 1] == links[1, 1] == 0
    # Extending the slot through both cells separates left from right.
    links, audit = _links(sheet, grid, voids={"F": [sh.box(1.25, -0.1, 1.75, 2.1)]})
    assert audit["split_cells"] == 2
    assert links[0, 0] * links[0, 1] == 0
    # Only an unsampled rim remains. The refinement hold must survive.
    land = {("P", "F"): sh.box(1.1, 0.1, 1.9, 0.9)}
    links, audit = _links(land, grid, voids={"F": [sh.box(1.2, 0.2, 1.8, 0.8)]})
    assert audit["unresolved_sheets"] == 1 and not links.any()


def test_partial_faces_add_only_supported_foil_width():
    g = th.Grid(0, 0, 4, 2, 1)
    p = sh.box(0, 0.25, 4, 0.75)
    links, evidence = _links({("P", "F"): p, ("Q", "B"): sh.box(0, 0, 4, 2)}, g)
    assert evidence["narrowed_links"] == 3
    assert links[0, 1] == pytest.approx(0.025)
    assert links[1, 1] == pytest.approx(0.020)


@pytest.mark.parametrize("pitch", [0.5, 0.25, 0.125])
def test_sheet_loss_matches_resistivity_times_squares(pitch):
    board, z = _saved([_mm([(0, 0), (8, 0), (8, 2), (0, 2)])])
    g = th.Grid(0, 0, 8, 2, pitch)
    metal = next(polygons(z, "F.Cu", z.GetFilledPolysList(k.F_Cu)))[1]
    mask = th._rasterize_polys([metal], g)
    faces, _ = face_widths(metal, mask, g, lambda: None)

    def contacts(x):
        return [(k.F_Cu, g.idx(x, y)) for y in range(g.ny)]

    sol = th._solve_net_electrical(
        {k.F_Cu: mask},
        {},
        contacts(0),
        contacts(g.nx - 1),
        3.0,
        g,
        {k.F_Cu: 1.0},
        {k.F_Cu: 0.0},
        20e-6,
        backend="cpu",
        width_frac={(k.F_Cu, "faces"): faces},
    )
    # Full-width contacts are at the first and last column centers.
    R = 1.72e-8 * (8 - pitch) / 2 / 34.8e-6
    assert sol["accounting"]["terminal_span_mV"] == pytest.approx(3000 * R, rel=1e-6)
    assert sol["accounting"]["terminal_work_W"] == pytest.approx(9 * R, rel=1e-6)


def _coupon():
    from pathlib import Path

    src = Path(__file__).resolve().parents[1] / "tests/fixtures/pcb-review/solid/coupon.kicad_pcb"
    board = k.LoadBoard(str(src))
    zone = next(iter(board.Zones()))
    return board, zone


@pytest.mark.parametrize("refuse_last", [False, True])
def test_summary_keeps_power_and_rise_bound_to_their_grid(tmp_path, monkeypatch, refuse_last):
    import json
    from pathlib import Path

    from cec_toolkit.thermal import screen

    folder = Path(__file__).resolve().parents[1] / "tests/fixtures/pcb-review/solid"
    modes = json.loads((folder / "pcb-review-profile.json").read_bytes())["thermal_modes"]
    solve = th.solve_board_thermal

    def trial(*args, **kwargs):
        result = solve(*args, **kwargs)
        if refuse_last and kwargs["grid_mm"] == 0.125:
            result.meta.update(
                operation_complete=False, operation_refusal="topology_grid_cell_limit"
            )
        return result

    monkeypatch.setattr(th, "solve_board_thermal", trial)
    receipt = screen(folder / "coupon.kicad_pcb", modes, tmp_path)
    row = json.loads(Path(receipt["report"]).read_bytes())["modes"][0]
    coarse, middle, fine = row["mesh"]["runs"]
    assert row["worst_rise_pitch_mm"] == coarse["pitch_mm"] == 0.5
    assert row["worst_rise_K"] == coarse["rise_K"]
    retained = middle if refuse_last else fine
    assert row["energy_pitch_mm"] == retained["pitch_mm"]
    assert row["energy"] == retained["energy"] != coarse["energy"]
    for run in (coarse, retained):
        assert run["energy"]["copper_W"] == pytest.approx(run["copper_W"]["BUS"])
    if refuse_last:
        assert fine["refusal"] == "topology_grid_cell_limit"
        assert not row["grid_convergence_verified"] and row["converged_rise_K"] is None
        assert row["field_status"] == "incomplete" and row["verdict"] != "PASS"
    else:
        assert row["grid_convergence_verified"] and row["converged_rise_K"] == fine["rise_K"]
        assert row["field_status"] == "computed" and row["verdict"] == "PASS"


def test_dcir_subcell_gap_opens_at_identical_occupancy():
    import cec_dcir as dc

    board, z = _coupon()
    layers = dc._cu_layers(board)

    def read():
        return dc.solve_net(
            board, "BUS", 2.0, layers, 0.5, src_refs=["J_IN1"], sink_refs=["J_OUT1"]
        )

    solid = read()
    assert solid and solid["face_support"]["F.Cu"]["blocked_links"] == 0
    # A 20 um gap halfway between center columns. Neither column disappears.
    slices = k.SHAPE_POLY_SET()
    for a, b in [(1, 10.24), (10.26, 19)]:
        i = slices.NewOutline()
        for x, y in _mm([(a, 2), (b, 2), (b, 10), (a, 10)]):
            slices.Append(x, y, i)
    z.SetFilledPolysList(k.F_Cu, slices)
    z.SetIsFilled(True)
    z.SetNeedRefill(False)
    caps = {}
    m = dc._raster(board, "BUS", layers, 0, 0, 0.5, 41, 25, support=caps)
    assert m[k.F_Cu][20:22, 10].all()
    assert caps[k.F_Cu][0][0, 20, 10] == 0
    assert read() is None


def test_passive_invalid_fill_preserves_terminal_proof_and_withholds_field(tmp_path):
    from cec_thermal_validation import observe
    from cec_thermal_overlay import _require_field
    from cec_toolkit.pour_fill import audit_pour_fill

    board, _ = _coupon()
    net = k.NETINFO_ITEM(board, "PASSIVE")
    board.Add(net)
    z = k.ZONE(board)
    z.SetLayer(k.B_Cu)
    z.SetNet(net)
    board.Add(z)
    z.Outline().NewOutline()
    for x, y in _mm([(1, 1), (19, 1), (19, 11), (1, 11)]):
        z.Outline().Append(x, y, 0)
    bad = k.SHAPE_POLY_SET()
    for d in (0, 7):
        i = bad.NewOutline()
        for x, y in _mm([(2 + d, 2), (6 + d, 6), (6 + d, 2), (2 + d, 6)]):
            bad.Append(x, y, i)
    z.SetFilledPolysList(k.B_Cu, bad)
    z.SetIsFilled(True)
    z.SetNeedRefill(False)
    path = tmp_path / "passive.kicad_pcb"
    assert k.SaveBoard(str(path), board)
    field = next(r for r in audit_pour_fill(path)["fields"] if r["net"] == "PASSIVE")
    assert field["invalid_outline_count"] == 2
    assert {row["outline"] for row in field["invalid_outlines"]} == {0, 1}
    result = th.solve_board_thermal(
        str(path),
        grid_mm=0.5,
        net_currents={"BUS": 2.0},
        src_sink_override={"BUS": dict(refs_src=["J_IN1"], refs_sink=["J_OUT1"])},
        backend="cpu",
        nonlinear=False,
        board_mask_enable=True,
    )
    obs = observe(result)
    assert obs["refusal"] == "invalid_native_fill:PASSIVE"
    assert "max_T" not in result.summary() and obs["refusal"] in result.summary()
    assert obs["topology_refusal"]["invalid_native_fill"]["layer"] == "B.Cu"
    assert obs["checks"]["native_terminal_identity"] and not obs["checks"]["budget_exhausted"]
    assert obs["rise_K"] is None and not obs["usable"]
    with pytest.raises(ValueError, match="thermal_field_unavailable"):
        _require_field(result)


def test_overlay_clips_display_at_board_edges_cutouts_and_excluded_cells(monkeypatch):
    from types import SimpleNamespace
    import cec_thermal_domain as domain
    from cec_thermal_overlay import _display_support

    mask = np.array([[True, True], [False, True]])
    result = SimpleNamespace(
        extent_mm=(0, 0, 2, 2), grid_mm=1, board_mask=mask, meta={"board_outline_used": True}
    )
    outline = sh.box(0, 0, 2, 2).difference(sh.box(0.7, -1, 0.9, 3))
    monkeypatch.setattr(domain, "outline_shape", lambda b: outline)
    shown = _display_support(
        None, result, np.array([-0.5, 0.5, 0.8, 1.5, 2.5]), np.array([0.5, 1.5])
    )
    np.testing.assert_array_equal(shown, [[0, 1, 0, 1, 0], [0, 0, 0, 1, 0]])


def test_overlay_never_erases_an_independent_island_or_shifts_cell_centers():
    from types import SimpleNamespace
    from cec_thermal_overlay import _layer_mask, _paint_pours, _image_extent

    Image = pytest.importorskip("PIL.Image")
    ring = sh.box(0, 0, 4, 4).difference(sh.box(1, 1, 3, 3))
    island = sh.box(1.5, 1.5, 2.5, 2.5)
    res = SimpleNamespace(extent_mm=(0, 0, 3.95, 3.95), grid_mm=0.25, T=np.zeros((16, 16)))
    assert _image_extent(res) == [0, 4, 4, 0]
    for objects in ([ring, island], [island, ring]):
        view = Image.new("L", (80, 80), 0)
        edges = _paint_pours(view, objects, lambda x: x / 50000, lambda y: y / 50000)
        assert len(edges) == 3
        assert view.getpixel((40, 40)) == 255 and view.getpixel((25, 25)) == 0
        assert _layer_mask(objects, res).sum() == 13 * 16


def test_cutout_has_its_own_diagonal_edges_without_phantom_bridge():
    from cec_pour_audit import _zone_polys

    chain = _mm(
        [
            (0, 0),
            (6, 0),
            (6, 4),
            (0, 4),
            (0, 2),
            (2, 2),
            (2, 3),
            (4, 3),
            (4, 1),
            (2, 1),
            (2, 2),
            (0, 2),
        ]
    )
    board, z = _saved([chain])
    pieces = _zone_polys(z, k.F_Cu, filled=True)
    assert len(pieces) == 1 and pieces[0][0].area == 20
    assert len(pieces[0][0].interiors) == 1


def test_elmer_retries_invalid_overlay_only_for_conforming_triangles(monkeypatch):
    from cec_elmer_validation import _coverage

    triangles = np.array([[(0, 0), (1, 0), (1, 1)], [(0, 0), (1, 1), (0, 1)]])
    crossed = sh.Polygon([(0, 0), (1, 1), (1, 0), (0, 1)])
    monkeypatch.setattr(sh, "coverage_union_all", lambda pieces: crossed)
    assert _coverage(triangles).equals(sh.box(0, 0, 1, 1))
    with pytest.raises(ValueError, match="overlapping"):
        _coverage(triangles[[0, 0]])


def test_elmer_equal_area_displacement_and_narrow_short_are_detected():
    from cec_elmer_validation import material_overlap

    native = sh.union_all([sh.box(0, 0, 4, 2), sh.box(4.001, 0, 8, 2)])
    clean = material_overlap(native, native)
    assert clean["within_spatial_screen"] and clean["missed_mm2"] == 0
    # Same total area with one end shifted. A net area test alone passes.
    shifted = sh.union_all([sh.box(0, 0.1, 4, 2.1), sh.box(4.001, 0, 8, 2)])
    row = material_overlap(native, shifted)
    assert row["native_mm2"] == pytest.approx(row["modeled_mm2"])
    assert row["excess_mm2"] == pytest.approx(0.4)
    assert row["missed_mm2"] == pytest.approx(0.4)
    assert not row["within_spatial_screen"]
    # A bridge below the area screen must still be detected by island matching.
    joined = native.union(sh.box(3.99, 0.9, 4.01, 1.1))
    row = material_overlap(native, joined)
    assert row["symmetric_difference_fraction"] < 0.01
    assert not row["one_to_one_components"] and not row["within_spatial_screen"]


def test_elmer_rechecks_prism_locations_and_depth(monkeypatch, tmp_path):
    import cec_elmer_coupon as coupon
    from cec_elmer_validation import _read_spatial
    from cec_toolkit.paths import sha

    # Board slices with a square bore. Body 2 appears both as a barrel
    # and as a separate fixture below the board.
    board_path = tmp_path / "board.kicad_pcb"
    native, z = _coupon()
    assert k.SaveBoard(str(board_path), native)
    domain = sh.box(0, 0, 5, 5)
    void = sh.box(2, 2, 3, 3)
    wall = sh.box(1, 1, 4, 4).difference(void)
    hot = [sh.box(0, 0, 1, 1)]
    foils = {"F.Cu": wall.union(hot[0]), "B.Cu": wall}
    stack = [("F.Cu", 0.1), (None, 0.8), ("B.Cu", 0.1)]
    monkeypatch.setattr(
        coupon, "section", lambda *args: (stack, domain, void, wall, hot, foils, {}, 1)
    )
    points = []
    prisms = []
    for j, (hi, lo) in enumerate([(0, -0.1), (-0.1, -0.9), (-0.9, -1.0), (-2.0, -3.0)]):
        for x in range(5):
            for y in range(5):
                center = sh.Point(x + 0.5, y + 0.5)
                if void.contains(center):
                    continue
                material = 2 if wall.contains(center) or j == 3 else 1
                if j == 0 and hot[0].contains(center):
                    material = 9
                for tri in [
                    [(x, y), (x + 1, y), (x, y + 1)],
                    [(x + 1, y), (x + 1, y + 1), (x, y + 1)],
                ]:
                    ids = []
                    for level in [lo, hi]:
                        for a, b in tri:
                            points.append((a, b, level))
                            ids.append(len(points))
                    prisms.append([len(prisms) + 1, material, 706, *ids])
    xyz = np.array(points) / 1000
    elements = np.array(prisms)
    report = dict(board_sha256=sha(board_path), plating_mm=0.025, planar_step_mm=0.85)
    assert _read_spatial(board_path, report, xyz, elements)["within_spatial_screen"]
    # Preserve the total heated area but incorrectly assign adjacent triangles.
    elements[:2, 1], elements[2:4, 1] = 1, 9
    bad = _read_spatial(board_path, report, xyz, elements)
    assert "heated_lands" in bad["errors"] and "F.Cu" in bad["errors"]
    xyz[0, 2] -= 0.001
    with pytest.raises(ValueError, match="Unaccounted|changed with depth"):
        _read_spatial(board_path, report, xyz, elements)


def test_elmer_rejects_missing_intermediate_time_even_if_count_and_endpoint_match(tmp_path):
    from cec_elmer_coupon import read_field

    (tmp_path / "mesh").mkdir()
    (tmp_path / "elmer.log").write_text("ALL DONE")
    post = tmp_path / "mesh/case.ep"

    def content(times):
        return "2 0 0 0\n" + "".join(f"#time {time}\n1.25\n.5\n" for time in times)

    post.write_text(content([50, 150, 250, 300]))
    assert read_field(tmp_path, 2, profile=[(50, 6)])[-1]["peak_rise_K"] == 1.25
    post.write_text(content([50, 150, 150, 300]))
    with pytest.raises(ValueError, match="out of order"):
        read_field(tmp_path, 2, profile=[(50, 6)])


def test_coarse_sheet_inventory_names_split_and_unsampled_copper():
    grid = th.Grid(0, 0, 4, 2, 1)
    slot = sh.box(1.7, -1, 1.9, 3)
    copper = sh.box(0, 0, 4, 2).difference(slot)
    link, row = _links({("P", "F"): copper, ("S", "B"): sh.box(1.0, 0.05, 3.0, 0.15)}, grid)
    assert link[0, 1] == 0
    assert row["unresolved_sheets"] == 1 and row["unresolved_sheet_samples"][0]["net"] == "S"
    assert row["split_cells"] == 2 and row["split_cell_samples"][0]["net"] == "P"
    assert row["split_cell_samples"][0]["xy_mm"] == [1.5, 0.5]


def test_partial_dc_inventory_never_clears_the_cross_section_screen(monkeypatch):
    import cec_constraints as checks
    from types import SimpleNamespace

    board = SimpleNamespace(Zones=lambda: [SimpleNamespace(GetNetname=lambda: "+12V")])
    monkeypatch.setattr(checks, "_track_count", lambda b: 2)
    monkeypatch.setattr(checks, "_param", lambda *a: 100.0)
    row = dict(I=2.0, j_p995_A_mm2=10.0, eff_cross_mm2=0.2, ir_drop_V=0.005)
    fields = {"+12V": row, "UNRESOLVED": None}
    monkeypatch.setattr(checks, "_dcir_solve", lambda *a: fields)
    passed, detail = checks._chk_min_cross(board, None, {})
    assert passed is None and "UNRESOLVED" in detail
    # A separate failure must remain visible even with a missing solution.
    row["j_p995_A_mm2"] = 150.0
    assert checks._chk_min_cross(board, None, {})[0] is False
