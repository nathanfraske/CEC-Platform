"""Conservation, geometry, convergence and negative controls for the layered study."""

import json
import math
import numpy as np
import pytest
import shapely as sh

import cec_thermal_fem as fem
import cec_thermal_layered as heat
import cec_thermal_planes as planes
from cec_thermal2d import ALPHA_CU, OZ_M, RHO_CU
from cec_toolkit.thermal_mesh import _results, _validate


def silent(*args):
    pass


@pytest.mark.parametrize("fracture", [False, True])
def test_native_thermal_boundary_witness_refuses_equal_area_displacement_and_missing_void(fracture):
    from types import SimpleNamespace
    from shapely.affinity import translate
    from test_native_hole_bridge_decode import holed
    from cec_filled_geometry import InvalidNativeFill, _polygon, verify_boundary

    poly = holed()
    if fracture:
        poly.Fracture(False)
    before = poly.Format()
    zone = SimpleNamespace(GetNetname=lambda: "N", m_Uuid=SimpleNamespace(AsString=lambda: "zone"))
    shape = _polygon(zone, "F.Cu", poly, 0)
    audit = {}
    verify_boundary(zone, "F.Cu", poly, 0, shape, audit)
    assert audit["F.Cu"]["holes"] == 2
    assert audit["F.Cu"]["decoded_holes"] == (2 if fracture else 0)
    for damaged in (translate(shape, xoff=1e-6), sh.Polygon(shape.exterior)):
        with pytest.raises(InvalidNativeFill, match="area changed") as exc:
            verify_boundary(zone, "F.Cu", poly, 0, damaged, audit)
        assert exc.value.finding["zone_uuids"] == ["zone"]
    assert audit["F.Cu"]["outlines"] == 1 and before == poly.Format()


def fixture():
    top, bottom = "F.Cu", "B.Cu"
    polygon = sh.box(0, 0, 6, 2)
    terms = {"one": sh.box(0, 0, 1, 2), "two": sh.box(5, 0, 6, 2)}
    m = dict(
        holes=[],
        sheets={"N": [(top, polygon, {}, terms)]},
        z={top: 0.0, bottom: 0.001},
        oz={top: 35e-6 / OZ_M, bottom: 35e-6 / OZ_M},
        domain=polygon,
        gaps={(top, bottom): 0.965},
    )
    return m, dict(
        src_branches_A=[dict(refs=["A"], pad_uuids=["one"], amps=1.0)],
        sink_branches_A=[dict(refs=["B"], pad_uuids=["two"], amps=1.0)],
    )


def test_linear_fem_uniform_lands_matches_integral_and_temperature_coefficient():
    pytest.importorskip("triangle")
    m, settings = fixture()
    errors = []
    for size in [0.4, 0.2, 0.1]:
        mesh = fem.build(m, "N", size, silent)
        bc = fem.boundary(mesh, settings, 1)
        first = fem.solve(mesh, bc, 18.0, 20.0, 20.0)[0]
        hot = fem.solve(mesh, bc, 18.0, 70.0, 70.0)[0]
        # Unit current rises linearly across the first mm, remains
        # constant for four mm, then falls linearly across the last mm.
        predicted = RHO_CU / 35e-6 * (4 + 2 / 3) / 2
        errors.append(abs(first["total_W"] / predicted - 1))
        assert hot["total_W"] / first["total_W"] == pytest.approx(1 + 50 * ALPHA_CU)
        assert abs(first["energy_error_W"]) < 1e-11
        assert first["kcl_residual_A"] < 1e-9
    assert errors[-1] < errors[0] and errors[-1] < 0.002


@pytest.mark.parametrize("degrees", [0, 45, 90])
def test_loaded_diagonal_needs_lateral_copper_even_when_grid_origins_agree(degrees):
    from shapely.affinity import rotate
    from cec_thermal_phase import PHASES

    pytest.importorskip("triangle")
    model, settings = fixture()
    model["domain"] = sh.box(0, 0, 10, 10)

    def band(start, end):
        return rotate(sh.box(start, 4.95, end, 5.05), degrees, origin=(5, 5))

    shape = band(0, 10)
    lands = {"one": band(0, 0.4), "two": band(9.6, 10)}
    model["sheets"]["N"] = [("F.Cu", shape, {}, lands)]
    mesh = fem.build(model, "N", 0.04, silent)
    bc = fem.boundary(mesh, settings, 1)
    _, _, joule, _, _ = fem.solve(mesh, bc, 18, 20, 20)
    # A solid opposite foil cannot supply an in-plane link on F.Cu.
    foils = {"F.Cu": shape, "B.Cu": model["domain"]}
    step = 10 / 36
    for phase in PHASES:
        window = (
            -np.asarray(phase) * step,
            (step, step),
            (0, 0),
            tuple(36 + int(x > 0) for x in phase),
        )
        H = heat.assemble(model, foils, {}, 0.28, 100, 18, silent, window=window, clip_outline=True)
        planar = H["grid"].planar(mesh["x"])
        audit = heat.spreading(H, mesh, planar, joule)
        # An axial strip on a cell boundary splits into parallel rows
        # without transverse copper. A half-cell shift restores that path.
        split = degrees == 45 or phase[int(degrees == 0)] == 0
        assert audit["review"] == split
        assert audit["split_sheets"] == int(split)
        if degrees == 45:
            assert audit["unresolved_W"] == pytest.approx(joule.sum())
            assert audit["examples"][0]["layer"] == "F.Cu"
        else:
            assert audit["unresolved_W"] == 0
            if split:
                assert audit["split_examples"][0]["loaded_components"] == 2


@pytest.mark.parametrize("rays", [16, 32, 64])
def test_a_connected_step_can_split_even_when_each_host_has_a_neighbour(rays):
    m, _ = fixture()
    m["domain"] = sh.box(0, 0, 6, 3)
    foil = sh.union_all(
        [
            sh.box(1, 1, 2.875, 1.375),
            sh.box(2.75, 1.1875, 3.25, 1.8125),
            sh.box(3.125, 1.625, 5, 2),
        ]
    )
    assert foil.geom_type == "Polygon" and foil.area == 1.671875
    H = heat.assemble(m, {"F.Cu": foil, "B.Cu": m["domain"]}, {}, 1, rays, 18, silent)
    sites = np.arange(7, 11)
    assert H["lateral_copper"][sites].all()
    mesh = dict(sheet_ranges=[(0, 0, 4)])
    w = np.array([0.001, 0.002, 0.002, 0.001])
    audit = heat.spreading(H, mesh, sites, w)
    assert audit["unresolved_W"] == 0 and audit["review"]
    assert audit["outside_largest_W"] == pytest.approx(0.003)
    assert audit["split_examples"][0]["loaded_components"] == 2
    assert not heat.spreading(H, mesh, sites + H["grid"].n, w)["review"]
    mesh["sheet_ranges"] = [(0, 0, 2), (1, 2, 4)]
    assert not heat.spreading(H, mesh, sites, w)["review"]


def test_two_single_host_islands_cannot_trigger_the_multicell_witness():
    H = dict(lateral_copper=np.zeros(2, bool), grid=heat.Grid(sh.box(0, 0, 2, 1), ["F.Cu"], 1))
    m = dict(sheet_ranges=[(0, 0, 2), (1, 2, 4)])
    assert not heat.spreading(H, m, np.array([0, 0, 1, 1]), np.ones(4))["review"]


def test_two_annuli_and_a_barrel_match_closed_form():
    pytest.importorskip("triangle")
    m, settings = fixture()

    def disk(r):
        return sh.Point(0, 0).buffer(r, quad_segs=64)

    inner, neck, outer = 0.25, 1.5, 2.0
    annulus = disk(outer).difference(disk(inner))
    land = disk(outer).difference(disk(neck))
    m["sheets"]["N"] = [
        (face, annulus, {1: "via"}, {key: land}) for face, key in zip(m["z"], ("one", "two"))
    ]
    m["holes"] = [
        planes.Drill(
            "via", "N", (0.0, 0.0), tuple(m["z"]), tuple(m["z"]), disk(inner), 2 * math.pi * inner
        )
    ]
    mesh = fem.build(m, "N", 0.08, silent)
    bc = fem.boundary(mesh, settings, 1)
    base = fem.solve(mesh, bc, 18.0, 20.0, 20.0)[0]
    thick = fem.solve(mesh, bc, 36.0, 20.0, 20.0)[0]
    # Integral of [I(r)/I]^2 dr/r with uniform injection over r in [neck,outer].
    a, b = neck, outer
    f = (b**4 * math.log(b / a) - b * b * (b * b - a * a) + (b**4 - a**4) / 4) / (
        b * b - a * a
    ) ** 2
    planar = RHO_CU / 35e-6 / math.pi * (math.log(a / inner) + f)
    axial = RHO_CU * 0.001 / (2 * math.pi * inner * 1e-3 * 18e-6)
    assert base["sheet_W"] == pytest.approx(planar, rel=0.004)
    assert base["barrel_W"] == pytest.approx(axial, rel=1e-8)
    assert thick["barrel_W"] == pytest.approx(axial / 2, rel=1e-8)
    assert thick["sheet_W"] == pytest.approx(base["sheet_W"], rel=1e-8)


def test_vertical_heat_matches_series_dielectric_and_combined_h():
    m, _ = fixture()
    # An exact one-dimensional solution. Heat the full top face. Air
    # cooling is enabled only on the bottom, by explicit assumption.
    H = heat.assemble(m, dict.fromkeys(m["z"], sh.Polygon()), {}, 0.5, 8, 18, silent)
    g = H["grid"]
    Q = np.zeros(g.total)
    Q[: g.n] = 0.01 / g.n
    T, ledger, _ = heat.solve_temperature(H, Q, 40.0, 0.0, backend="direct")
    t2 = 0.01 / (40 * 12e-6)
    t1 = t2 + 0.01 * 0.001 / (heat.K_FR4 * 12e-6)
    assert T[: g.n] == pytest.approx(t1, rel=1e-7)
    assert T[g.n :] == pytest.approx(t2, rel=1e-7)
    assert ledger["bottom_W"] == pytest.approx(0.01)
    assert ledger["top_W"] == 0
    assert abs(ledger["residual_W"]) < 1e-11
    with pytest.raises(ValueError, match="cooling|combined_h"):
        heat.solve_temperature(H, Q, 0, 0.5)


def test_gap_between_two_occupied_cells_blocks_sheet_without_blocking_fr4():
    slab = sh.box(0, 0, 2, 1)
    cut = slab.difference(sh.box(0.99, -1, 1.01, 2))
    f, c = heat.strips(cut, (0, 0), (1, 1), (2, 1), 16, 0)
    assert c[0] == pytest.approx([0.99, 0.99])
    assert f[0, 0] == 0
    half = slab.difference(sh.box(0.99, -1, 1.01, 0.5))
    assert heat.strips(half, (0, 0), (1, 1), (2, 1), 16, 0)[0][0, 0] == 0.5


def test_wrong_or_unflashed_barrel_cannot_create_a_contact():
    aperture = sh.Point(0, 0).buffer(0.2)
    full = sh.box(-1, -1, 1, 1)
    layers = ("A", "B", "C")
    h = planes.Drill("id", "N", (0.0, 0.0), layers, ("A", "C"), aperture, 1.0)
    shape, ports = planes.pierce(full, [h], "A", "N")
    assert list(ports.values()) == ["id"]
    assert not shape.contains(sh.Point(0, 0))
    for net, layer in [("N", "B"), ("OTHER", "A")]:
        with pytest.raises(ValueError, match="unresolved_bore_contact"):
            planes.pierce(full, [h], layer, net)
    with pytest.raises(ValueError, match="unproved_drill_ring"):
        planes.pierce(sh.box(-1, -1, 0.1, 1), [h], "A", "N")


def test_terminals_on_different_islands_never_tied_by_a_bank(monkeypatch):
    m, _ = fixture()
    sheet = m["sheets"]["N"][0][1]
    split = sheet.difference(sh.box(3, -1, 3.001, 3))
    terminals = m["sheets"]["N"][0][-1]
    monkeypatch.setattr(planes, "_pad_shape", lambda obj, layer: obj)
    plan = dict(
        sides={
            side: [dict(native=terminals[key], layers=["F.Cu"], uuid=key, pad="1", ref=key)]
            for key, side in zip(terminals, ("src", "sink"))
        },
        native_net_items=3,
    )
    with pytest.raises(ValueError, match="terminal_open"):
        planes.bind("N", plan, {("N", "F.Cu"): split}, [], {0: "F.Cu"}, sheet, silent)
    hole = planes.Drill("npth", "", (3, 1), ("F.Cu", "B.Cu"), (), sh.box(2.9, -0.1, 3.1, 2.1), 0)
    with pytest.raises(ValueError, match="terminal_open"):
        planes.bind("N", plan, {("N", "F.Cu"): sheet}, [hole], {0: "F.Cu"}, sheet, silent)


def test_branch_currents_are_explicit_and_conserved():
    mesh = dict(
        n=4, terminals={str(i): (np.array([i]), np.array([float(i + 1)])) for i in range(4)}
    )

    def bank(pads, amps):
        return dict(refs=["U1"], pad_uuids=pads, amps=amps)

    ov = dict(
        src_branches_A=[bank(["0", "1"], 3.0), bank(["2"], 2.0)], sink_branches_A=[bank(["3"], 5.0)]
    )
    assert fem.boundary(mesh, ov, 5.0)[0] == pytest.approx([1, 2, 2, -5])
    assert fem.boundary(mesh, ov, 5.0, "equal_pad")[0] == pytest.approx([1.5, 1.5, 2, -5])
    with pytest.raises(ValueError, match="mismatch"):
        fem.boundary(mesh, ov, 6.0)
    ov["sink_branches_A"][0]["pad_uuids"] = ["0"]
    with pytest.raises(ValueError, match="overlapping"):
        fem.boundary(mesh, ov, 5.0)


def test_discarded_or_incomplete_modes_cannot_pass(tmp_path):
    from cec_toolkit.thermal import _mesh_follow_up

    mode = dict(
        id="x",
        rise_limit_K=30,
        linear=True,
        scenario=dict(
            net_currents={"n": 1},
            h_eff=40,
            ambient=25,
            src_sink_override={
                "n": dict(
                    source_pad_uuids=["a"],
                    sink_pad_uuids=["b"],
                    src_branches_A=[dict(pad_uuids=["a"])],
                    sink_branches_A=[dict(pad_uuids=["b"])],
                )
            },
        ),
    )
    design = dict(
        board_sha256="abc",
        thermal_modes=[mode],
        allocations=dict(x=dict(circuits_A={"a": 1}, series_W={})),
        declaration=dict(circuits={"a": dict(max_loop_drop_mV=5)}),
    )
    args = dict(mode="x", plating_um=18)
    with pytest.raises(ValueError, match="sha256"):
        _validate(design, "other", args)
    with pytest.raises(ValueError, match="grids"):
        _validate(design, "abc", dict(args, grids_mm=[0.8, 0.8, 0.8]))
    _validate(design, "abc", args)
    result = _results(design, mode, [])
    assert not result["qualification"] and not result["grid_sensitivity_passed"]
    assert result["status"] == "review" and result["unassessed_limits"]
    (tmp_path / "design-intent.json").write_text(json.dumps(design))
    choices = _mesh_follow_up(
        "checked", tmp_path, "abc", design, [dict(id="x", verdict="FAIL", scenario=mode)]
    )
    assert choices[0]["tool"] == "board_thermal_mesh" and choices[0]["diagnostic_only"]
    assert choices[0]["requires"] == ["plating_um"]
    assert not _mesh_follow_up("checked", tmp_path, "another", design, [])
    mode["scenario"]["r_contact_mohm"] = {"A": 2}
    with pytest.raises(ValueError, match="supported_linear"):
        _validate(design, "abc", args)


def test_an_extra_grid_must_not_be_dropped_or_silently_passed():
    from cec_thermal_phase import PHASES
    from cec_thermal_refine import FACTORS

    mode = dict(id="study", rise_limit_K=30)
    design = dict(
        allocations={"study": dict(circuits_A={}, series_W={})},
        connections={},
        declaration={"circuits": {}},
    )
    runs = [
        dict(
            pitch_mm=pitch,
            rise_K=rise,
            peak_layer="F.Cu",
            peak_mm=[3, 4],
            currents_A={},
            bank_potentials={},
            copper_W={},
            copper_bins_W={},
            component_W=1.0,
            usable=True,
            local_refinement=dict(
                complete=True,
                findings=[],
                levels=[
                    dict(factor=f, cases=[dict(offset_cells=p, rise_K=rise) for p in PHASES])
                    for f in FACTORS
                ],
            ),
            phase_review=dict(
                complete=True,
                findings=[],
                cases=[dict(offset_cells=p, rise_K=rise) for p in PHASES],
            ),
        )
        for pitch, rise in zip([0.8, 0.56, 0.4, 0.32], [24.00, 23.01, 22.29, 23.30])
    ]
    assert _results(design, mode, runs[:3])["grid_sensitivity_passed"]
    runs[0]["fields"] = {"P": {"lateral_copper": {"review": True}}}
    audit = _results(design, mode, runs[:3])
    assert "unresolved_lateral_copper:P" in audit["grid_errors"]
    assert not audit["grid_sensitivity_passed"] and audit["status"] == "review"
    del runs[0]["fields"]
    local = runs[2].pop("local_refinement")
    replay = _results(design, mode, runs[:3])
    assert replay["raw_grid_sensitivity_passed"] and not replay["grid_sensitivity_passed"]
    assert replay["grid_errors"] == ["local_refinement_unassessed"]
    runs[2]["local_refinement"] = local
    last = local["levels"][-1]["cases"]
    last[0]["centroid_control"] = dict(rise_K=30.4)
    control = _results(design, mode, runs[:3])
    assert control["limit_findings"] == ["centroid_control_rise_limit_exceeded"]
    assert control["worst_centroid_control_rise_K"] == 30.4
    assert control["status"] == "limits_exceeded"
    del last[0]["centroid_control"]
    saved = last.pop()
    last[0]["rise_K"] = 31.0
    replay = _results(design, mode, runs[:3])
    assert not replay["local_refinement_complete"]
    assert replay["worst_refined_rise_K"] == 31.0 and replay["worst_rise_K"] == 24.0
    assert replay["limit_findings"] == ["refined_rise_limit_exceeded"]
    assert replay["status"] == "limits_exceeded"
    last[0]["rise_K"] = runs[2]["rise_K"]
    last.append(saved)
    assert not _results(design, mode, runs[:3], 4)["grid_sensitivity_passed"]
    replay = _results(design, mode, runs, 4)
    assert replay["grid_errors"] == ["grid_phase_pitch_change", "temperature_change"]
    assert not replay["grid_sensitivity_passed"] and not replay["qualification"]
    assert replay["status"] == "review"
    # Each within-pitch spread can be below 1 K while an offset changes by more than 1 K.
    runs[0]["phase_review"]["cases"][1]["rise_K"] += 0.3
    replay = _results(design, mode, runs[:3])
    assert replay["raw_grid_sensitivity_passed"] and not replay["grid_sensitivity_passed"]
    assert replay["grid_errors"] == ["grid_phase_pitch_change"]
    assert replay["changes"][0]["phase_changes"][1]["change_K"] == pytest.approx(-1.29)
    runs[0].pop("phase_review")
    replay = _results(design, mode, runs[:3])
    assert replay["raw_grid_sensitivity_passed"] and not replay["grid_sensitivity_passed"]
    assert replay["grid_errors"] == ["grid_phase_unassessed"]
    runs[0]["phase_review"] = dict(
        complete=True,
        findings=["grid_phase_temperature_change"],
        cases=[dict(offset_cells=p, rise_K=31) for p in PHASES],
    )
    replay = _results(design, mode, runs[:3])
    assert replay["worst_rise_K"] == 24 and replay["worst_local_phase_rise_K"] == 31
    assert replay["limit_findings"] == ["phase_rise_limit_exceeded"]
    assert not replay["grid_sensitivity_passed"] and replay["status"] == "limits_exceeded"


def test_full_coupled_coupon_reconciles_loss_heat_and_feedback():
    pytest.importorskip("triangle")
    m, settings = fixture()
    scenario = dict(
        net_currents={"N": 1.0},
        t_plating_um=18.0,
        ambient=25.0,
        h_eff=40.0,
        src_sink_override={"N": settings},
        component_power={"L1": 0.001},
    )
    source = sh.box(2, 0, 4, 2)
    foils = {"F.Cu": m["domain"], "B.Cu": sh.Polygon()}

    def run(iters):
        return heat.coupled(
            m,
            foils,
            {"L1": ("F.Cu", source)},
            scenario,
            0.5,
            silent,
            thermal_backend="direct",
            phase_check=True,
            max_iter=iters,
        )

    with pytest.raises(ValueError, match="iteration_not_converged"):
        run(1)
    report, field, Q = run(10)
    assert Q.sum() == pytest.approx(report["energy"]["copper_W"] + 0.001)
    assert report["iterations"][-1]["copper_W"] > report["iterations"][0]["copper_W"]
    assert report["rise_K"] == pytest.approx(np.max(field))
    assert "phase_window_at_board_edge" in report["phase_review"]["reason"]
    assert abs(report["energy"]["residual_W"]) < 1e-11
    assert sum(report["copper_bins_W"].values()) == pytest.approx(report["copper_W"]["N"])
    json.dumps(report, allow_nan=False)


def test_high_impedance_tap_offsets_do_not_inject_or_short():
    pytest.importorskip("triangle")
    m, settings = fixture()

    def run():
        mesh = fem.build(m, "N", 0.15, silent)
        bc = fem.boundary(mesh, settings, 1)
        return fem.solve(mesh, bc, 18.0, 20.0, 20.0)[0]

    baseline = run()
    m["probes"] = {"N": {0: {"S.1": ("id", sh.box(2.9, 0.8, 3.1, 1.2))}}}
    with_tap = run()
    assert baseline["total_W"] == with_tap["total_W"]
    assert baseline["pad_mean_mV"] == with_tap["pad_mean_mV"]
    offset = with_tap["open_circuit_taps"]["S.1"]["tap_minus_bank_mV"]
    assert offset["src"][0] == pytest.approx(-500 * baseline["total_W"], rel=0.001)
    assert offset["sink"][0] == pytest.approx(500 * baseline["total_W"], rel=0.001)
    z = {"a": 0, "b": 0.25, "c": 1}
    i, w = fem._wall_probe({"a": 7, "c": 12}, z, "b")
    assert list(i) == [7, 12] and list(w) == [0.75, 0.25]
    assert fem._wall_probe({"a": 4}, z, "c")[1].sum() == 1


def test_large_plane_witness_remains_strict_and_probes_need_active_material():
    import time
    import cec_thermal2d as th
    import cec_thermal_faces as faces
    import cec_thermal_raster_topology as tt
    from test_thermal_raster_topology import _board

    board, _, _ = _board()
    layers = th._enabled_std_layers(board, dict(th.STD_CU_LAYERS))
    net = "RENAMED_NATIVE_RAIL"
    deadline = time.monotonic() + 15
    plans, _ = tt._native_plan(
        board,
        {net: 1},
        {net: dict(refs_src=["SOURCE_X"], refs_sink=["LOAD_Y"])},
        layers,
        tt.LIMITS,
        deadline,
    )
    plan = dict(plans[net], native_net_items=513)
    metal = faces.conductors(board, layers, [net], True, silent)
    key = net, "F.Cu"
    evidence = tt._physical_terminal_witness(board, net, plan, tt.LIMITS, deadline, metal)
    assert evidence["geometry_only"] and evidence["kind"] == "drilled_plane_terminal_connectivity"
    assert not evidence["conductance_or_ampacity_qualified"]
    model = dict(sheets={net: [("F.Cu", metal[key], {}, {})]}, holes=[])
    assert "SOURCE_X.91" in planes.voltage_taps(board, model, layers, ["SOURCE_X.91"])[net][0]
    with pytest.raises(ValueError, match="missing_or_ambiguous"):
        planes.voltage_taps(board, model, layers, ["SOURCE_X.1"])
    with pytest.raises(ValueError, match="unique"):
        planes.voltage_taps(board, model, layers, ["SOURCE_X.91"] * 2)
    model["sheets"][net] = []
    with pytest.raises(ValueError, match="outside_active"):
        planes.voltage_taps(board, model, layers, ["SOURCE_X.91"])
    # An unmodeled slot or isolated same-net label defeats the proof.
    metal[key] = metal[key].difference(sh.box(1.80, 0, 1.800002, 4))
    with pytest.raises(tt.PreflightRefusal, match="terminal_open"):
        tt._physical_terminal_witness(board, net, plan, tt.LIMITS, deadline, metal)
