"""Independent physics, native copper geometry and package-delay regressions."""

import math
import re

import numpy as np
import pytest
from scipy.special import ellipk

import cec_hf_channel as hf


def test_paired_return_has_constant_pitch_tangent_stems_and_expected_differential_length():
    from cec_hf_pair_geometry import coupled_return_cap

    center = np.array([12.5, -1.0])
    result = coupled_return_cap(center, 37.0, 0.52, 0.82, 0.125, 0.105, 0.24, 0.46)
    p, n = result["inner"], result["outer"]
    assert n["length_mm"] - p["length_mm"] == pytest.approx(math.pi * 0.230)
    assert result["opposing_bundle_edge_gap_mm"] == pytest.approx(0.685)
    for first, second in zip(p["path"], n["path"]):
        assert np.linalg.norm(np.asarray(first["points"]) - np.asarray(second["points"]), axis=1) == pytest.approx(0.230)
    for leg in (p, n):
        entry, cap, exit_path = [np.asarray(x["points"]) for x in leg["path"]]
        assert np.allclose(entry[-1], cap[0]) and np.allclose(exit_path[0], cap[-1])
        assert np.dot(entry[1] - entry[0], cap[0] - center) == pytest.approx(0.0, abs=1e-12)
        assert np.dot(exit_path[1] - exit_path[0], cap[-1] - center) == pytest.approx(0.0, abs=1e-12)


def test_paired_return_rejects_overlapping_bundles_and_too_small_inner_radius():
    from cec_hf_pair_geometry import coupled_return_cap

    for center_radius, min_radius, self_gap in ((0.31, 0.21, 0.1), (0.4, 0.1, 0.50)):
        with pytest.raises(ValueError):
            coupled_return_cap((0, 0), 0, center_radius, 0.8, 0.125, 0.105, min_radius, self_gap)


def test_centered_thin_strip_matches_exact_elliptic_solution():
    half_height, width, er = 0.120, 0.160, 4.0
    sec = hf.Section(((half_height, er),), ((half_height, er),), 0.0)
    modulus = math.tanh(math.pi * width / (4 * half_height))
    expected = 30 * math.pi / math.sqrt(er) * ellipk(1 - modulus**2) / ellipk(modulus**2)
    coarse, _ = hf.field(sec, width, step=0.009)
    fine, delay = hf.field(sec, width, step=0.003)
    assert abs(fine - expected) < 0.011 * expected
    assert abs(fine - expected) < abs(coarse - expected)
    assert delay == pytest.approx(math.sqrt(er) * 1e9 / hf.C0, rel=1e-9)


def test_isolated_surface_and_widely_separated_pair():
    from cec_impedance import z0_microstrip

    sec = hf.Section(((0.1, 4.31),), (), 0.0)
    iso, _ = hf.field(sec, 0.2, step=0.004)
    near, _ = hf.field(sec, 0.2, 0.10, step=0.004)
    far, _ = hf.field(sec, 0.2, 1.5, step=0.004)
    assert iso == pytest.approx(z0_microstrip(0.2, h_mm=0.1, er=4.31, t_mm=0), rel=0.025)
    assert near < far
    assert far == pytest.approx(2 * iso, rel=0.01)


def test_asymmetric_two_dielectric_line_is_invariant_to_board_flip():
    a = hf.Section(((0.1, 4.31),), ((0.16, 3.45),), 0.0)
    b = hf.Section(a.above, a.below, 0.0)
    assert np.allclose(hf.field(a, 0.15, 0.13), hf.field(b, 0.15, 0.13), rtol=0.002)
    coated = hf.Section(((0.1, 4.1),), (), 0.035, 0.014, 0.03, 0.015, 3.8)
    bare = hf.Section(((0.1, 4.1),), (), 0.035, 0.014)
    assert hf.field(coated, 0.15, 0.12)[0] < hf.field(bare, 0.15, 0.12)[0]


def test_width_synthesis_does_not_report_unattainable_target_as_matched():
    spec = {
        "sections": {"inner": {"below": [[0.1, 4.0]], "above": [[0.1, 4.0]], "copper_mm": 0.015}},
        "manufacturing": {
            "min_width_mm": 0.12,
            "max_width_mm": 0.14,
            "width_grid_mm": 0.005,
            "min_gap_mm": 0.11,
            "pair_gaps_mm": [0.09, 0.11],
            "mesh_mm": 0.012,
            "validation_mesh_mm": 0.008,
        },
        "targets": [{"name": "wide", "mode": "differential", "ohms": 150.0, "design_band_ohm": 1.0}],
    }
    row = hf.synthesis(spec)[0]
    assert row["within_design_band"] is False
    assert row["width_mm"] == 0.12 and row["edge_gap_mm"] == 0.11


def test_native_filled_slit_intersects_diagonal_at_correct_stations():
    import pcbnew as pcb
    from shapely.geometry import LineString

    board = pcb.BOARD()
    ground = pcb.NETINFO_ITEM(board, "GND")
    board.Add(ground)
    z = pcb.ZONE(board)
    z.SetLayer(pcb.B_Cu)
    z.SetNet(ground)
    board.Add(z)
    poly = pcb.SHAPE_POLY_SET()
    poly.NewOutline()
    for x, y in [(0, 0), (20, 0), (20, 12), (0, 12)]:
        poly.Append(pcb.FromMM(x), pcb.FromMM(y), 0, -1)
    hole = poly.NewHole(0)
    for x, y in [(8, 3), (8, 6), (10, 6), (10, 3)]:
        poly.Append(pcb.FromMM(x), pcb.FromMM(y), 0, hole)
    poly.Fracture()
    z.SetFilledPolysList(pcb.B_Cu, poly)
    z.SetIsFilled(True)
    z.SetNeedRefill(False)
    line = LineString([(0.7, 4.0), (19.3, 5.4)])
    plane = hf.FilledPlane(board, "B.Cu", "GND", pcb)
    missing = plane.missing(line)
    assert len(missing) == 1
    a, b = missing[0]
    assert b - a == pytest.approx(2 * line.length / 18.6, abs=0.000001)
    assert line.interpolate(a).x == pytest.approx(8.0)
    assert line.interpolate(b).x == pytest.approx(10.0)
    plane.verify(line, missing)
    z.SetNeedRefill(True)
    with pytest.raises(ValueError, match="Refill"):
        hf.FilledPlane(board, "B.Cu", "GND", pcb)


def test_perpendicular_mate_is_a_transition_not_a_coupled_pair():
    from shapely import STRtree
    from shapely.geometry import LineString

    a = LineString([(0, 0), (6, 0)])
    for mate, mode in [
        (LineString([(0, 0.3), (6, 0.3)]), "coupled"),
        (LineString([(3, 0.3), (3, 4)]), "transition"),
    ]:
        observed, gap = hf.paired_section(
            dict(mate="B", width=0.1, line=a), 3.0, [dict(width=0.1, line=mate)], STRtree([mate]), 0.8
        )
        assert observed == mode
        if mode == "coupled":
            assert gap == pytest.approx(0.2)


def test_mapping_uses_the_declared_leg_and_keeps_the_series_segment():
    rule = re.compile(r"HOST_TX[0-3](?:_SRC)?_(?P<leg>[PN])")
    rows = [(rule, "PCIe", ["P", "N"])]
    targets = {"PCIe": dict(mode="differential", ohms=85.0)}
    assert hf.rule_for("HOST_TX3_SRC_N", rows, targets) == ("PCIe", 85.0, "HOST_TX3_SRC_P")
    assert hf.rule_for("HOST_TX1_P", rows, targets) == ("PCIe", 85.0, "HOST_TX1_N")
    assert hf.rule_for("HOST_TX1_CLK", rows, targets) is None


def test_stack_extractor_preserves_native_material_and_detects_foil_change(tmp_path):
    path = tmp_path / "example.kicad_pcb"
    path.write_text("""(kicad_pcb (version 20260101) (setup (stackup
        (layer "F.Cu" (type "copper") (thickness 0.035))
        (layer "dielectric 1" (type "prepreg") (thickness 0.100) (material "FR4") (epsilon_r 4.31))
        (layer "In1.Cu" (type "copper") (thickness 0.0152)))))""")
    rows = hf.board_stack(path)
    assert rows[1]["sublayers"][0]["material"] == "FR4"
    profile = dict(
        sections={"a": dict(below=[[0.1, 4.31]], above=[], copper_mm=0.035)},
        layers={"F.Cu": dict(section="a", references=["In1.Cu"])},
    )
    assert hf.crosscheck_stack(rows, profile)["F.Cu"] == "matches copper and laminate"
    profile["sections"]["a"]["copper_mm"] = 0.046
    assert "differs" in hf.crosscheck_stack(rows, profile)["F.Cu"]


def test_stripline_requires_distinct_opposing_planes_and_surface_requires_outer_copper():
    native = []
    for i, name in enumerate(("F.Cu", "In1.Cu", "B.Cu")):
        if i:
            native.append(
                dict(layer=f"dielectric {i}", type="core", sublayers=[dict(thickness=0.1, epsilon_r=4.0)])
            )
        native.append(dict(layer=name, type="copper", sublayers=[dict(thickness=0.02)]))
    section = dict(below=[[0.1, 4.0]], above=[[0.1, 4.0]], copper_mm=0.02)
    mapping = dict(section="signal", references=["F.Cu", "F.Cu"])
    config = dict(sections={"signal": section}, layers={"In1.Cu": mapping})
    assert "each side" in hf.crosscheck_stack(native, config)["In1.Cu"]
    mapping["references"] = ["F.Cu", "B.Cu"]
    assert hf.crosscheck_stack(native, config)["In1.Cu"] == "matches copper and laminate"
    section["above"] = []
    mapping["references"] = ["B.Cu"]
    assert "outer copper" in hf.crosscheck_stack(native, config)["In1.Cu"]


def flight(name, base, pmin, pmax, tol=5):
    return dict(
        group="pair",
        member=name,
        board_ps=base,
        package_min_ps=pmin,
        package_max_ps=pmax,
        external_min_ps=0,
        external_max_ps=0,
        tuning_ps_per_mm=5,
        tolerance_ps=tol,
    )


def test_tuning_preserves_package_extrema_and_only_adds_needed_length():
    result = hf.tuning_plan([flight("P", 100, 3, 5), flight("N", 107, 2, 4)])[0]
    assert result["initial_independent_skew_ps"] == 8
    assert result["planned_independent_skew_ps"] == 5
    assert dict((r["member"], r["additional_mm"]) for r in result["members"]) == {"P": 0.6, "N": 0.0}
    rows = [flight("A", 10, 0, 6), flight("B", 16, 0, 6)]
    assert hf.tuning_plan(rows)[0]["status"] == "uncertainty-exceeds-budget"


def test_pair_area_counts_both_reversing_lobes_and_is_independent_of_leg_orientation():
    from cec_hf_pair_geometry import projected_area, separation
    from shapely.geometry import LineString

    p = LineString([(0, 0), (10, 0)])
    n = LineString([(10, 0.2), (0, 0.2)])
    assert projected_area(p, n) == pytest.approx((2.0, 2.0))
    metrics = separation(p, n, 0.08, 0.215 * 1.5)
    assert metrics["maximum_center_separation_mm"] == pytest.approx(0.2)
    assert metrics["parallel_and_within_fraction"] == 1.0
    crossing = LineString([(0, 1), (5, -1), (10, 1)])
    signed, absolute = projected_area(p, crossing)
    assert signed == pytest.approx(0.0)
    assert absolute == pytest.approx(5.0)


def test_same_net_fold_reports_close_opposing_limbs_and_ignores_local_straight():
    from cec_hf_pair_geometry import same_net_folds, joined
    from shapely.geometry import LineString

    straight = LineString([(0, 0), (3, 0)])
    assert same_net_folds(straight, 0.10, 0.05, 0.3, 0.6)["exposed_conductor_mm"] == 0.0
    folded = LineString([(0, 0), (3, 0), (3, 0.24), (0, 0.24)])
    hazard = same_net_folds(folded, 0.1, 0.04, 0.30, 0.6)
    assert hazard["exposed_conductor_mm"] > 5.0
    assert hazard["antiparallel_conductor_mm"] > 5.0
    assert hazard["minimum_detected_edge_gap_mm"] == pytest.approx(0.14, abs=0.003)
    other = LineString([(3.000003, 0), (6, 1)])
    assert len(joined([straight, other])) == 1


def test_transition_return_rejects_ground_barrel_that_cannot_reach_both_reference_planes():
    import pcbnew as k
    from cec_hf_pair_geometry import transition_returns

    b = k.BOARD()
    b.SetCopperLayerCount(6)
    ground = k.NETINFO_ITEM(b, "GND")
    signal = k.NETINFO_ITEM(b, "DATA_P")
    b.Add(ground)
    b.Add(signal)

    def via(x, net, typ, bottom):
        v = k.PCB_VIA(b)
        v.SetViaType(typ)
        v.SetLayerPair(k.F_Cu, bottom)
        v.SetPosition(k.VECTOR2I(k.FromMM(x), 0))
        v.SetWidth(k.FromMM(0.4))
        v.SetDrill(k.FromMM(0.2))
        v.SetNet(net)
        b.Add(v)

    via(0.0, signal, k.VIATYPE_THROUGH, k.B_Cu)
    via(0.45, ground, k.VIATYPE_BLIND, k.In1_Cu)
    via(1.30, ground, k.VIATYPE_THROUGH, k.B_Cu)
    for l, sign in ((k.F_Cu, -1), (k.In2_Cu, 1)):
        t = k.PCB_TRACK(b)
        t.SetStart(k.VECTOR2I(0, 0))
        t.SetEnd(k.VECTOR2I(sign * 1000000, 0))
        t.SetWidth(100000)
        t.SetLayer(l)
        t.SetNet(signal)
        b.Add(t)
    b.BuildConnectivity()
    spec = dict(
        reference_net="GND",
        layers={"F.Cu": dict(references=["In1.Cu"]), "In2.Cu": dict(references=["In1.Cu", "In3.Cu"])},
    )
    r = transition_returns(b, {"DATA_P"}, spec, k)[0]
    assert r["nearest_spanning_ground_barrel"]["distance_mm"] == pytest.approx(1.30)


def test_cost_prefers_compact_mated_lines_and_fold_infeasibility_is_reported():
    from cec_hf_pair_geometry import pair_cost, fold_choices
    from shapely.geometry import LineString

    p = LineString([(0, 0), (8, 0)])
    n = LineString([(0, 0.215), (8, 0.215)])
    detour = LineString([(0, 0.215), (1, 3.0), (7, 3.0), (8, 0.215)])
    assert pair_cost((p, n), 0.110, 0.105)["cost"] < pair_cost((p, detour), 0.110, 0.105)["cost"]
    assert not fold_choices([0.40], 2.0, 0.11, 0.35, 0.20, 0.15)


@pytest.mark.parametrize("added,periods", [(0.22, 2), (2.0, 2)])
def test_localized_fold_adds_exact_length_with_tangent_native_arcs(added, periods):
    from cec_hf_pair_geometry import fold_window

    shape = fold_window(2.8, added, periods)
    total = 0.0
    previous = None
    prior_tangent = None
    for primitive in shape["primitives"]:
        pts = np.array(primitive["points"])
        a, b = pts[0], pts[-1]
        if previous is not None:
            assert np.linalg.norm(a - previous) < 1e-7
        if primitive["kind"] == "L":
            first = last = (b - a) / np.linalg.norm(b - a)
            total += np.linalg.norm(b - a)
        else:
            u, v = pts[1] - a, b - a
            center = a + np.linalg.solve(2 * np.array([u, v]), [u @ u, v @ v])
            r = np.linalg.norm(a - center)
            angle = 2 * math.atan2(
                np.linalg.norm(b - a) / 2, math.sqrt(max(0.0, r**2 - (np.linalg.norm(b - a) / 2) ** 2))
            )
            total += angle * r
            s = 1 if np.linalg.det(np.array([u, v])) > 0 else -1
            t = lambda x: s * np.array([-x[1], x[0]]) / r
            first, last = t(a - center), t(b - center)
        if prior_tangent is not None:
            assert first @ prior_tangent > 1 - 1e-7
        else:
            assert first[0] == pytest.approx(1)
        previous = b
        prior_tangent = last
    assert total == pytest.approx(2.8 + added, abs=1e-7)
    assert prior_tangent[0] == pytest.approx(1)


def test_native_loop_detector_finds_same_net_midspan_via_bypass_without_a_drc_short():
    import pcbnew as pcb
    from cec_hf_pair_geometry import native_topology

    board = pcb.BOARD()
    sig = pcb.NETINFO_ITEM(board, "P")
    board.Add(sig)

    def track(layer, x0, x1):
        t = pcb.PCB_TRACK(board)
        t.SetLayer(layer)
        t.SetWidth(130000)
        t.SetStart(pcb.VECTOR2I(x0 * 1000000, 0))
        t.SetEnd(pcb.VECTOR2I(x1 * 1000000, 0))
        t.SetNet(sig)
        board.Add(t)

    for x in (0, 2):
        via = pcb.PCB_VIA(board)
        via.SetWidth(450000)
        via.SetDrill(250000)
        via.SetPosition(pcb.VECTOR2I(x * 1000000, 0))
        via.SetNet(sig)
        board.Add(via)
    track(pcb.F_Cu, -1, 3)
    board.BuildConnectivity()
    assert native_topology(board, {"P"}, pcb)["P"]["native_multilayer_cycle_count"] == 0
    track(pcb.B_Cu, 0, 2)
    board.BuildConnectivity()
    report = native_topology(board, {"P"}, pcb)["P"]
    assert report["native_multilayer_cycle_count"] == 1
    assert len(report["cycles"][0]) == 4


def test_bottom_smd_uses_its_copper_set_when_contracting_touching_tracks():
    import pcbnew as pcb
    from cec_hf_pair_geometry import native_topology

    b = pcb.BOARD()
    n = pcb.NETINFO_ITEM(b, "DATA")
    b.Add(n)
    f = pcb.FOOTPRINT(b)
    f.SetReference("J1")
    b.Add(f)
    p = pcb.PAD(f)
    p.SetNumber("1")
    p.SetAttribute(pcb.PAD_ATTRIB_SMD)
    layers = pcb.LSET()
    layers.AddLayer(pcb.B_Cu)
    p.SetLayerSet(layers)
    p.SetSize(pcb.VECTOR2I(400000, 400000))
    p.SetPosition(pcb.VECTOR2I(1000000, 0))
    p.SetNet(n)
    f.Add(p)
    v = pcb.PCB_VIA(b)
    v.SetWidth(450000)
    v.SetDrill(250000)
    v.SetPosition(pcb.VECTOR2I(900000, 0))
    v.SetNet(n)
    b.Add(v)
    for layer, start, end in ((pcb.F_Cu, 900000, 2000000), (pcb.B_Cu, 850000, 1100000)):
        t = pcb.PCB_TRACK(b)
        t.SetStart(pcb.VECTOR2I(start, 0))
        t.SetEnd(pcb.VECTOR2I(end, 0))
        t.SetWidth(120000)
        t.SetLayer(layer)
        t.SetNet(n)
        b.Add(t)
    b.BuildConnectivity()
    result = native_topology(b, {"DATA"}, pcb)["DATA"]
    assert not result["branch_nodes"] and result["native_multilayer_cycle_count"] == 0


def test_renamed_foils_bind_by_enabled_layer_id_without_overriding_dielectrics():
    from types import SimpleNamespace

    def board(names):
        return SimpleNamespace(
            GetEnabledLayers=lambda: SimpleNamespace(CuStack=lambda: range(len(names))),
            GetLayerName=names.__getitem__,
        )

    pcb = SimpleNamespace(LayerName=["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"].__getitem__)
    native = [
        dict(type="copper", layer="F.Cu", sublayers=[dict(thickness=0.035)]),
        dict(type="prepreg", layer="dielectric 1", sublayers=[dict(thickness=0.1, epsilon_r=4.1)]),
        dict(type="copper", layer="In1.Cu", sublayers=[dict(thickness=0.0152)]),
    ]
    spec = dict(
        sections=dict(top=dict(copper_mm=0.035, above=[], below=[[0.1, 4.1]])),
        layers={"F.Cu": dict(section="top", references=["GND"])},
    )
    labels = ["F.Cu", "GND", "SIG2", "B.Cu"]
    stack, local, names = hf.resolve_stack_layers(board(labels), pcb, native, spec)
    assert names["In2.Cu"] == "SIG2"
    assert hf.crosscheck_stack(stack, local)["F.Cu"] == "matches copper and laminate"
    assert native[2]["layer"] == "In1.Cu"
    spec["layers"]["F.Cu"]["references"] = ["In1.Cu"]
    spec["sections"]["top"]["copper_mm"] = 0.070
    stack, local, _ = hf.resolve_stack_layers(board(labels), pcb, native, spec)
    assert local["layers"]["F.Cu"]["references"] == ["GND"]
    assert "thickness differs" in hf.crosscheck_stack(stack, local)["F.Cu"]
    with pytest.raises(ValueError, match="Ambiguous"):
        hf.resolve_stack_layers(board(["F.Cu", "In2.Cu", "SIG2", "B.Cu"]), pcb, native, spec)
