"""Independent electrical controls, omission mutations and a complete KiCad byte replay."""

import copy
import importlib.util
import json
from pathlib import Path

import numpy as np
import pcbnew as k
import pytest
import shapely as sh

from cec_toolkit.bus_budget import budget, validate
from cec_toolkit.bus_geometry import process_gaps
from cec_toolkit.bus_patch import EPS, capacitance, transfer, raster
from cec_toolkit.bus_physics import analyze
from cec_toolkit.bus_survey import discover
from cec_toolkit.bus_transient import Ladder, crossing, sweep, build
from cec_toolkit.paths import sha

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "byte_example", ROOT / "docs/examples/bus-physics/make_board.py"
)
example = importlib.util.module_from_spec(spec)
spec.loader.exec_module(example)


def measured(p):
    return {
        n: dict(
            status="ok",
            arrival_ps=[99, 100, 101],
            self_coupling=dict(status="no_close_parallel_spans"),
        )
        for n in p["legs"]
    }


def test_installed_flight_replaces_socket_allowance_and_uses_independent_corners():
    p = example.profile()
    validate(p)
    issues = []
    r = budget(p, measured(p), issues)
    assert not issues
    assert r["devices"][0]["ck_minus_dqs_ps"] == pytest.approx([195.4, 200, 204.6])
    assert r["devices"][0]["data"][0]["base_reserve_ps"] == pytest.approx(5.4)
    assert r["lanes"]["byte"]["data"][0]["base_reserve_ps"] == pytest.approx(6.4)
    assert r["devices"][0]["calibration"] == "within_window"


def test_rank_corner_device_split_and_missing_flight_distinct_from_zero():
    p = example.profile()
    dev = p["ranks"]["rank0"][0]
    p["ranks"]["rank1"] = copy.deepcopy([dev])
    p["ranks"]["rank2"] = copy.deepcopy([dev])
    p["ranks"]["rank3"] = []
    del p["ranks"]["rank1"][0]["flight_ps"]["DDR_CK0_N"]
    for n in p["clocks"]["clock"]:
        p["ranks"]["rank2"][0]["flight_ps"][n] = [38, 41, 44]
    issues = []
    r = budget(p, measured(p), issues)
    a, b, c = r["devices"]
    assert a["calibration"] == "within_window"
    assert b["calibration"] == "unmeasured" and "ck_minus_dqs_ps" not in b
    assert c["calibration"] == "outside_window" and c["ck_minus_dqs_ps"][1] > 0
    assert {"device_map_required", "device_delays_missing", "installed_ck_window"} <= {
        q["reason"] for q in issues
    }


def test_no_credit_for_missing_strobe_and_no_guessed_rank():
    p = example.profile()
    p.pop("ranks")
    m = measured(p)
    m["DDR_DQS0_N"]["arrival_ps"] = [280, 281, 282]
    m["DDR_DQS0_P"]["arrival_ps"] = [280, 281, 282]
    issues = []
    r = budget(p, m, issues)
    assert r["devices"] == []
    assert r["lanes"]["byte"]["clock_scenarios"]["clock"]["required_module_difference_ps"][
        0
    ] == pytest.approx(183.6)
    assert "rank_map_required" in {q["reason"] for q in issues}
    m["DDR_DQS0_N"]["status"] = "ambiguous"
    lane = budget(p, m, [])["lanes"]["byte"]
    assert not lane["clock_scenarios"]
    assert all("base_reserve_ps" not in q for q in lane["data"])


@pytest.mark.parametrize(
    "change",
    [
        lambda p: p["lanes"][0]["dq"].pop(),
        lambda p: p["lanes"][0].update(dm="DDR_DQ1"),
        lambda p: p["legs"]["DDR_DQ1"].update(sink_ps=2),
        lambda p: p["legs"]["DDR_DQ1"].update(package_ps=[1, 0, 2]),
        lambda p: p["legs"]["DDR_DQ1"].update(package_ps=True),
        lambda p: p["ranks"]["rank0"][0].update(clock="CK1"),
        lambda p: p.update(pair_limit_ps=float("nan")),
        lambda p: p["layout"].update(references={"F.Cu": ["F.Cu"]}),
        lambda p: p["ranks"]["rank0"].append(p["ranks"]["rank0"][0]),
    ],
)
def test_invalid_contract(change):
    p = example.profile()
    change(p)
    with pytest.raises(ValueError):
        validate(p)


def test_unresolved_fold_cannot_be_credited_to_the_group():
    p = example.profile()
    m = measured(p)
    m["DDR_DQS0_P"]["self_coupling"] = dict(status="review", reason="fold_coverage_disagreement")
    issues = []
    result = budget(p, m, issues)["lanes"]["byte"]
    assert result["fold_holds"] == {"DDR_DQS0_P": "fold_coverage_disagreement"}
    assert result["corrected_byte_reserve_ps"] is None
    assert any(r["reason"] == "folds_unresolved" for r in issues)


def test_single_change_per_case_and_full_byte_gate():
    from cec_toolkit.bus_budget import sensitivities

    p = example.profile()
    t = budget(p, measured(p), [])
    result = dict(coverage=dict(byte_edges=dict(byte=dict(missing=[]))), transients={})
    key = "DDR_DQS0_P/DDR_DQS0_N"
    for name, shift in [("faster", -1.0), ("slower", 1.0)]:
        shifts = {
            n: dict(data_minus_strobe_change_ps=shift, absolute_erosion_ps=1.5)
            for n in [*p["lanes"][0]["dq"], "DDR_DM0"]
        }
        shifts[key] = dict(p_minus_n_change_ps=0, absolute_erosion_ps=0.1)
        result["transients"][name] = dict(
            status="sensitivity", direction="write", max_delta_ps=0.1, relative=shifts
        )
    sensitivities(p, t, result, [])
    group = t["lanes"]["byte"]
    assert group["corrected_byte_reserve_ps"] == pytest.approx(4.9)
    assert group["data"][0]["sensitivity"]["cases"][0]["signed_reserve_ps"] == pytest.approx(5.2)


def test_inventory_sweep_finds_candidates_without_conflating_parallel_buses():
    def land(ref):
        return dict(ref=ref, selector=ref + ".1")

    nets = {
        n: [land("U1"), land("J1")]
        for n in [
            "DDR_DQS0_P",
            "DDR_DQS0_N",
            "DDR_DQ9",
            "QSPI_DQ0",
            "DDR_VREF",
            "SW1",
            "USB_SHIELD",
            "CLK",
            "SENSE5V_HI",
        ]
    }
    nets["DDR_DQS0_N"].append(land("U2"))
    nets["DDR_VREF"].append(land("C8"))
    r = discover(nets)
    assert {x["net"] for x in r["findings"] if x["kind"] == "outside_byte_model"} == {
        "DDR_DQS0_P",
        "DDR_DQS0_N",
        "DDR_DQ9",
    }
    assert {
        "asymmetric_pair_loads",
        "multidrop_or_missing_terminal",
        "clock_without_path",
        "shared_reference",
        "possible_switch_node",
        "possible_sense_path",
        "shield_boundary",
    } <= {x["kind"] for x in r["findings"]}


def test_interface_and_reference_survey_is_independent_of_bindings():
    def terminal(name, x):
        return dict(ref=name.split(".")[0], selector=name, xy_mm=[x, 0])

    nets = {
        "DDR_VREF": [
            terminal("U1.1", 0),
            terminal("J1.4", 8),
            terminal("C1.1", 2),
            terminal("C2.1", 7),
        ],
        "OTHER": [terminal("C2.2", 7)],
        "GND": [terminal("C1.2", 2)],
        "CLK": [terminal("J1.8", 8)],
    }
    data = dict(connections=dict(clk=dict(net="CLK", role="clock")))
    r = discover(nets, data)["physical_scope"]
    assert r["signal_bindings_without_loop"] == ["clk"]
    assert r["connector_candidates"][0]["unbound"] == ["DDR_VREF"]
    assert r["rail_candidates"][0]["farthest"]["straight_mm"] == 6
    assert r["rail_candidates"][0]["ground_cap_candidates"] == ["C1"]


def test_process_gaps_use_physical_strokes_and_reject_buried_endcaps():
    def item(n, start, x0, x1, y):
        return dict(
            line=sh.LineString([(x0, y), (x1, y)]),
            order=start,
            uid=str(start),
            net=n,
            width=0.1,
            start=start,
        )

    items = [item("P", 0, 0, 1, 0), item("P", 8, 1, 0, 0.115)]
    row = process_gaps(items, 0.01, 0.1)[0]
    assert row["closure_possible"] and row["gap_mm"] == pytest.approx(0.015)
    assert not process_gaps(items, 0.006, 0.1)[0]["closure_possible"]
    items = [item("P", 0, 0, 1, 0), item("P", 1, 1, 1.115, 0), item("P", 2, 1.115, 2, 0)]
    assert not process_gaps(items, 0.01, 0.1)


def test_parallel_plate_charge_conservation_neumann_edges_and_dielectric_series():
    grid = np.full((3, 5, 8), -1)
    grid[0] = 0
    grid[-1] = 1
    c = capacitance(grid, 0.1, 0.1, [0.04, 0.06], [3.0, 5.0], np.zeros((5, 8), bool))
    analytical = EPS * 0.4 / (0.04 / 3 + 0.06 / 5)
    np.testing.assert_allclose(c, analytical * np.array([[1, -1], [-1, 1]]), rtol=1e-9)


def test_charge_neutral_island_and_mounted_impedance_change_only_anchored_port():
    c = np.array([[1.0, -1.0, 0.0], [-1.0, 2.0, -1.0], [0.0, -1.0, 1.0]])
    a = transfer(c, 0, 2, [], 1e8)
    assert a["transfer_v_per_v"][1] == pytest.approx([0.5, 0.0])
    b = transfer(c, 0, 2, [(1, 2, 0.02, 1.0, 10000.0)], 1e8)
    assert abs(b["transfer_v_per_v"][1][0]) < 0.01
    assert b["drive_admittance_ms"][0] > 0
    with pytest.raises(ValueError, match="singular"):
        transfer(np.zeros((3, 3)), 0, 2, [], 1e8)


def test_field_preserves_unresolved_island_and_budget_as_holds():
    layers = ["A", "B"]
    parts = [
        dict(port=0, layer="A", geom=sh.box(0, 0, 0.001, 0.001)),
        dict(port=1, layer="B", geom=sh.box(0, 0, 1, 1)),
    ]
    case = dict(bounds_mm=[0, 0, 1, 1], epsilon_r=[4])
    with pytest.raises(ValueError, match="subcell"):
        raster(parts, [], sh.Polygon(), layers, dict(A=0, B=0.1), case, 0.1)
    with pytest.raises(ValueError, match="budget"):
        raster(parts, [], sh.Polygon(), layers, dict(A=0, B=0.1), case, 0.001)


def test_matched_line_delay_and_dc_level():
    m = Ladder()
    a = m.node()
    z = m.line(a, 100.0, 50.0, 1.0)
    t = np.arange(0, 500, 0.5)
    drive = 0.5 + 0.5 * np.tanh((t - 160) / 25)
    v = m.solve([(a, z)], [(50.0, 50.0, 0.0, 0.0)], drive[None, :], 0.5)[0]
    assert crossing(t, v - 0.25, 1)[0] == pytest.approx(260, abs=0.08)
    assert v[-1] == pytest.approx(0.5, abs=0.0001)


@pytest.mark.parametrize(
    "v,reason",
    [([-1, 1, -1, 1], "recrossing"), ([-1, -0.1, -0.01], "missing"), ([-1, 0, 0, 1], "plateau")],
)
def test_invalid_receiver_decisions(v, reason):
    with pytest.raises(ValueError, match=reason):
        crossing(np.arange(len(v)), np.array(v), 1)


def toy():
    p = example.profile()
    ids = {n: n for n in p["legs"]}
    case = example.stimulus(ids)
    routes = {
        n: [
            dict(
                layer="F.Cu", uid=n, a=(0, y), b=(19, y), width_mm=0.2, straight=True, ps=114, mm=19
            )
        ]
        for y, n in zip([0, 0.5, 1], case["ports"])
    }
    return p, routes, case


def test_reversing_physical_strip_reverses_mutual_l_and_capacitive_endpoints():
    p, routes, case = toy()
    m, ports = build(p, routes, case, 1)
    first, second = ports[:2]
    assert m.c[first[0], second[0]] < 0 and m.l[0, len(m.ends) // 3] > 0
    routes["DDR_DQS0_N"][0].update(a=(19, 0.5), b=(0, 0.5))
    rev, _ = build(p, routes, case, 1)
    assert rev.c[first[0], second[1]] == pytest.approx(m.c[first[0], second[0]])
    assert rev.c[first[0], second[0]] == 0
    assert rev.l[0, 2 * len(m.ends) // 3 - 1] == pytest.approx(-m.l[0, len(m.ends) // 3])


def test_threshold_changes_single_ended_crossing_only_and_mesh_hold():
    p, routes, case = toy()
    noisy = sweep(p, routes, case)
    assert noisy["status"] == "sensitivity"
    case["vref"] = [[0, 0.5], [900, 0.5]]
    quiet = sweep(p, routes, case)
    for n in ("DDR_DQS0_P", "DDR_DQS0_N", "DDR_DQS0_P/DDR_DQS0_N"):
        assert quiet["fine"]["edges"][n] == noisy["fine"]["edges"][n]
    assert (
        quiet["fine"]["edges"]["DDR_DQ0"]["crossing_ps"]
        < noisy["fine"]["edges"]["DDR_DQ0"]["crossing_ps"]
    )
    case["tolerance_ps"] = 1e-10
    case["direction"] = "read"
    for spec in case["ports"].values():
        spec["edge"] *= -1
    hold = sweep(p, routes, case)
    assert hold["status"] == "mesh_disagreement" and "relative" not in hold


def test_excess_launch_l_is_passive_and_stub_is_open():
    p, routes, case = toy()
    for i, n in enumerate(case["ports"]):
        routes[n].append(dict(uid=str(i), layer="barrel", ps=4, stubs_mm=[0, 1.1]))
    with pytest.raises(ValueError, match="launch_model_required"):
        build(p, routes, case, 1)
    case["launch"] = dict(
        extra_nh=0.1, pad_pf=0.2, stub_ps_per_mm=7, stub_ohm=55, mutual_nh=[["0", "1", 0.2]]
    )
    with pytest.raises(ValueError, match="nonpassive_launch"):
        build(p, routes, case, 1)
    case["launch"]["mutual_nh"][0][2] = -0.03
    model, ports = build(p, routes, case, 1)
    assert sum(v == -0.03 for v in model.l.values()) == 2
    assert (
        len(
            [
                b
                for a, b in model.ends
                if b not in {e[0] for e in model.ends} and b not in {u[1] for u in ports}
            ]
        )
        == 3
    )


def test_actual_waveform_interpolation_and_overlapping_bank_refusal():
    p, routes, case = toy()
    case["banks"] *= 2
    with pytest.raises(ValueError, match="overlapping_stations"):
        build(p, routes, case, 1)
    case["banks"].pop()
    victim = case["ports"]["DDR_DQ0"]
    victim.pop("rise_ps")
    victim.update(
        waveform=[[-120, 0], [-40, 0.12], [0, 0.5], [40, 0.88], [120, 1]], basis="Test ramp"
    )
    r = sweep(p, routes, case)
    assert 250 < r["fine"]["edges"]["DDR_DQ0"]["crossing_ps"] < 350


def test_saved_patch_ties_only_the_plated_component_and_keeps_other_metal(tmp_path):
    from types import SimpleNamespace
    from cec_toolkit.bus_patch import native_parts

    board, data = example.write(tmp_path / "case")
    b = k.LoadBoard(str(board))
    item = next(t for t in b.GetTracks() if t.GetNetname() == "GND")
    t = k.PCB_TRACK(b)
    t.SetLayer(k.F_Cu)
    t.SetStart(example.pt(3.55, 9.50))
    t.SetEnd(example.pt(3.95, 9.50))
    t.SetNet(item.GetNet())
    t.SetWidth(100000)
    b.Add(t)
    b.BuildConnectivity()
    k.ZONE_FILLER(b).Fill(b.Zones())
    assert k.SaveBoard(str(board), b)
    obj = SimpleNamespace(board=k.LoadBoard(str(board)), layers=data["stack"])
    case = dict(layers=["F.Cu", "In1.Cu"], bounds_mm=[2.5, 9.25, 4.05, 9.8])
    parts, walls, holes = native_parts(obj, case)
    assert len(walls) == 1
    assert holes.contains(sh.Point(3, 9.5))
    ports = {q["port"] for q in parts if q["net"] == "GND"}
    assert len(ports) == 2
    assert {q["layer"] for q in parts if q["port"] == walls[0][1]} == {"F.Cu", "In1.Cu"}
    assert all(not q["geom"].contains(sh.Point(3, 9.5)) for q in parts)


def test_under_land_access_does_not_hide_an_exposed_tip(tmp_path):
    from cec_toolkit.bus_geometry import unmatched
    from cec_toolkit.bus_physics import measure

    board, data = example.write(tmp_path / "case")
    native, _, _ = measure(board, data["bus_physics"], [])
    for name, x in [("inside", 3.1), ("outside", 3.18), ("endcap", 3.14)]:
        t = k.PCB_TRACK(native.board)
        t.SetLayer(k.F_Cu)
        t.SetStart(example.pt(3, 4))
        t.SetEnd(example.pt(x, 4))
        t.SetWidth(50000)
        native.tracks[name] = t
    covered, exposed = unmatched(native, "DDR_DQ0", [], ["inside", "outside", "endcap"])
    assert exposed == ["outside", "endcap"] and covered[0]["uuid"] == "inside"


def test_longer_unbranched_terminal_access_keeps_two_conventions(tmp_path):
    board, data = example.write(tmp_path / "case")
    b = k.LoadBoard(str(board))
    trace = next(t for t in b.GetTracks() if t.GetNetname() == "DDR_DQ0")
    trace.SetEnd(example.pt(21.90, 4))
    for a, z in [((21.90, 4), (21.95, 4.09)), ((21.95, 4.09), (22, 4))]:
        t = k.PCB_TRACK(b)
        t.SetLayer(k.F_Cu)
        t.SetNet(trace.GetNet())
        t.SetWidth(145000)
        t.SetStart(example.pt(*a))
        t.SetEnd(example.pt(*z))
        b.Add(t)
    b.BuildConnectivity()
    k.ZONE_FILLER(b).Fill(b.Zones())
    assert k.SaveBoard(str(board), b)
    p = data["bus_physics"]
    p.pop("transients")
    result = analyze(board, p)
    bit = result["measured"]["DDR_DQ0"]
    assert bit["native_continuity"] and bit["status"] == "ok"
    assert bit["access_sensitivity"]["full_centerline_ps"] > bit["board_ps"]
    assert bit["arrival_ps"][2] == pytest.approx(
        bit["access_sensitivity"]["full_centerline_ps"] + 21
    )
    assert any(i["type"] == "bus_access_review" for i in result["issues"])
    assert result["timing"]["lanes"]["byte"]["corrected_byte_reserve_ps"] is None


def test_native_measurement_and_isolated_hold(tmp_path):
    board, data = example.write(tmp_path / "case")
    p = data["bus_physics"]
    digest = sha(board)
    p["patches"]["off_metal"] = copy.deepcopy(p["patches"]["launch_slice"])
    p["patches"]["off_metal"]["anchors"]["signal"]["at_mm"] = [9.5, 3.19]
    r = analyze(board, p)
    assert r["summary"]["ordered_routes"] == 13 and not r["release_authority"]
    assert r["patches"]["launch_slice"]["status"] == "sensitivity"
    assert r["patches"]["off_metal"]["reason"] == "patch_terminal_not_on_saved_metal"
    assert r["measured"]["DDR_DQ0"]["board_ps"] == pytest.approx(114.0)
    assert r["timing"]["devices"][0]["calibration"] == "within_window"
    assert r["layout"]["projection"]["DDR_DQ0"]["review_mm"] == 0
    assert r["coverage"]["byte_edges"]["byte"]["covered"] == {"write:DDR_DQ0:+1": ["write"]}
    assert sha(board) == digest
    with pytest.raises(ValueError, match="digest"):
        analyze(board, dict(p, board_sha256="a" * 64))


@pytest.mark.parametrize("mutation", ["open", "dnp", "extra_pad", "slot", "stub"])
def test_native_fail_closed(tmp_path, mutation):
    board, data = example.write(tmp_path / "case")
    p = data["bus_physics"]
    b = k.LoadBoard(str(board))
    t = next(x for x in b.GetTracks() if x.GetNetname() == "DDR_DQ0")
    if mutation == "open":
        b.Remove(t)
    elif mutation == "stub":
        stub = k.PCB_TRACK(b)
        stub.SetLayer(k.F_Cu)
        stub.SetStart(example.pt(12, 4))
        stub.SetEnd(example.pt(12, 4.32))
        stub.SetWidth(100000)
        stub.SetNet(t.GetNet())
        b.Add(stub)
    elif mutation == "dnp":
        next(x for x in b.GetFootprints() if x.GetReference() == "TX").SetDNP(True)
    else:
        fp = k.FOOTPRINT(b)
        fp.SetReference("TP1")
        b.Add(fp)
        pad = k.PAD(fp)
        pad.SetPosition(example.pt(12, 4))
        pad.SetSize(example.pt(0.4, 0.4))
        if mutation == "slot":
            pad.SetAttribute(k.PAD_ATTRIB_NPTH)
            pad.SetDrillSize(example.pt(0.4, 0.4))
        else:
            pad.SetAttribute(k.PAD_ATTRIB_SMD)
            pad.SetLayerSet(k.LSET.FrontMask())
            pad.SetNet(t.GetNet())
            pad.SetNumber("1")
        fp.Add(pad)
    b.BuildConnectivity()
    k.ZONE_FILLER(b).Fill(b.Zones())
    assert k.SaveBoard(str(board), b)
    r = analyze(board, p)
    if mutation == "slot":
        assert r["layout"]["projection"]["DDR_DQ0"]["review_mm"] > 0
    else:
        assert r["measured"]["DDR_DQ0"]["status"] != "ok"
        assert "base_reserve_ps" not in r["timing"]["lanes"]["byte"]["data"][0]
        assert r["transients"]["write"]["status"] == "unmeasured"


def test_registered_operation_and_intent_receiving(tmp_path):
    from cec_toolkit.runtime import invoke

    board, data = example.write(tmp_path / "case")
    intent = board.parent / "pcb-intent.json"
    digest = sha(board)

    def call(name, **args):
        result = invoke(name, args, tmp_path)
        assert result["ok"], str(result)[:1400]
        return result

    direct = call("board_bus_physics", board=str(board), profile=str(intent))
    assert direct["summary"]["board_sha256"] == digest
    assert direct["summary"]["summary"]["ordered_routes"] == 13
    received = call("board_intent", board=str(board))
    assert received["design_intent"]["bus_physics"]["devices"] == 1
    start = call("bulk_begin", board=str(board), intent="Byte coverage test")
    intent.write_text("{}")
    report = call("bulk_receive", session=start["session"])
    queue = json.loads(Path(report["repair_queue"]["report"]).read_text())
    assert any(r["rule"] == "bus_model_missing" for r in queue["rows"])
    assert sha(board) == digest
