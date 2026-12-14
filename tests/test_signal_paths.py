"""Ordered orientation checks, populated links, and real via-only contacts."""

import json
from pathlib import Path

import pcbnew as k
import pytest

import cec_swig_guard
from cec_toolkit.design import compile_design
from cec_toolkit.design_native import bind, inventory
from cec_toolkit.review import _route_limits
from cec_toolkit.signal_graph import SignalGraph, Unmeasured

cec_swig_guard.pin()
EXAMPLE = Path(__file__).parents[1] / "docs/examples/pcb-intent/ordered-pairs.json"


def pad(fp, num, net, xy, layer=k.F_Cu):
    p = k.PAD(fp)
    p.SetNumber(num)
    p.SetAttribute(k.PAD_ATTRIB_SMD)
    p.SetShape(k.PAD_SHAPE_RECT)
    p.SetSize(k.VECTOR2I(400000, 400000))
    faces = k.LSET()
    faces.AddLayer(layer)
    p.SetLayerSet(faces)
    p.SetNet(net)
    p.SetPosition(k.VECTOR2I_MM(*xy))
    fp.Add(p)
    return p


def track(b, net, start, end):
    t = k.PCB_TRACK(b)
    t.SetLayer(k.F_Cu)
    t.SetWidth(100000)
    t.SetStart(k.VECTOR2I_MM(*start))
    t.SetEnd(k.VECTOR2I_MM(*end))
    t.SetNet(b.FindNet(net))
    b.Add(t)
    return t


@pytest.fixture
def reversible():
    b = k.BOARD()
    nets = {}
    for name in ("P", "N", "NA", "GND"):
        nets[name] = k.NETINFO_ITEM(b, name)
        b.Add(nets[name])
    for ref, pins in {
        "J1": [
            ("A6", "P", 1, 1),
            ("B6", "P", 5, 3),
            ("A7", "NA", 1, 6),
            ("B7", "N", 6, 8),
            ("G", "GND", 1, 10),
        ],
        "U1": [("8", "P", 11, 1), ("7", "N", 11, 6), ("G", "GND", 11, 10)],
        "D1": [("3", "NA", 3, 6), ("4", "N", 4, 6), ("6", "P", 7, 3)],
    }.items():
        fp = k.FOOTPRINT(b)
        fp.SetReference(ref)
        fp.SetValue("LINK" if ref == "D1" else ref)
        fp.SetFPID(k.LIB_ID("fixture", "native"))
        b.Add(fp)
        for num, net, x, y in pins:
            pad(fp, num, nets[net], (x, y))
    # Two mid-span tees lie inside one native track. Neither is a track endpoint.
    track(b, "P", (1, 1), (11, 1))
    track(b, "P", (5, 1), (5, 3))
    track(b, "P", (7, 1), (7, 3))
    track(b, "N", (4, 6), (11, 6))
    track(b, "N", (6, 6), (6, 8))
    track(b, "NA", (1, 6), (3, 6))
    track(b, "GND", (1, 10), (11, 10))
    b.BuildConnectivity()
    return b, json.loads(EXAMPLE.read_text())


def test_example_runs_through_design_compiler(reversible, tmp_path):
    b, data = reversible
    path = tmp_path / "synthetic.kicad_pcb"
    assert k.SaveBoard(str(path), b)
    (tmp_path / "pcb-intent.json").write_text(json.dumps(data))
    report = compile_design(path, tmp_path)
    assert not report["issues"] and not report["route_findings"]
    a, b = (report["pairs"][case] for case in ("A", "B"))
    assert a["within_limits"] and b["within_limits"]
    assert a["path_delta_mm"] == b["path_delta_mm"] == 1
    assert a["positive_minus_negative_mm"] == {"trace": 1, "traversed_barrel": 0, "path": 1}
    assert b["negative"]["inactive_links"] == ["IO2"]
    assert a["positive"]["path_mm"] == 10 and a["negative"]["path_mm"] == 9
    assert b["positive"]["path_mm"] == 8 and b["negative"]["path_mm"] == 7
    assert a["positive"]["branch_trace_mm"] == 4 and b["positive"]["branch_trace_mm"] == 6
    assert a["negative"]["branch_trace_mm"] == 2 and b["negative"]["branch_trace_mm"] == 4
    assert b["negative"]["by_net"]["NA"]["inactive_net"]
    assert a["negative"]["links"][0]["ref"] == "D1" and a["negative"]["conditional_on_population"]
    assert not a["negative"]["bare_continuity"] and b["negative"]["bare_continuity"]
    assert all(r["native_continuity"] for r in report["connections"].values())
    for case in a, b:
        assert any(p["pads"] == ["D1.6"] for p in case["positive"]["by_net"]["P"]["off_path"])
        for side in ("positive", "negative"):
            for name, net in case[side]["by_net"].items():
                assert (
                    net["active_trace_mm"] + net["branch_trace_mm"]
                    == report["measurements"][name]["total_mm"]
                )
    assert not report["release_authority"]


def test_ordered_link_refuses_a_shortcut_even_if_the_centerline_is_a_tree(reversible):
    board, data = reversible
    incoming = next(t for t in board.GetTracks() if t.GetNetname() == "NA")
    incoming.SetEnd(k.VECTOR2I_MM(2.5, 6))
    for a, b in [
        ((2.5, 6), (2.5, 5)),
        ((2.5, 5), (1.5, 5)),
        ((1.5, 5), (1.5, 7)),
        ((1.5, 7), (3, 7)),
        ((3, 7), (3, 6)),
    ]:
        track(board, "NA", a, b)
    board.BuildConnectivity()
    _, _, issues, _, pairs = bind(board, data, inventory(board))
    # The second orientation also sees NA as a branch behind a populated link.
    for name in ("A", "B"):
        pair = pairs[name]
        assert pair["status"] == "unmeasured" and pair["path_delta_mm"] is None
        assert pair["negative"]["path_mm"] is None and pair["within_limits"] is None
        assert pair["negative"]["reason"] == "ambiguous_planar_shortcut:NA"
    assert [r["type"] for r in issues].count("pair_path_unmeasured") == 2


def test_budget_failures_surface_independently(reversible):
    board, data = reversible
    data["pairs"]["A"].update(max_path_delta_mm=0.9, max_path_mm=9, max_branch_trace_mm=3)
    _, _, issues, _, pairs = bind(board, data, inventory(board))
    assert {r["type"] for r in issues} == {
        "max_path_mm",
        "max_path_delta_mm",
        "max_branch_trace_mm",
    }
    assert pairs["A"]["within_limits"] is False and pairs["B"]["within_limits"] is True
    assert all(i["id"] == "A" for i in issues)


@pytest.mark.parametrize(
    "error", ["reversed", "missing", "omitted", "unbound", "alias", "bad_budget", "duplicate"]
)
def test_reject_inconsistent_paths(reversible, error):
    board, data = reversible
    case = data["pairs"]["A"]
    if error == "reversed":
        case["negative"].reverse()
    elif error == "missing":
        case["negative"][1]["link"] = "unknown"
    elif error == "omitted":
        del case["negative"][1]
    elif error == "unbound":
        data["components"].clear()
    elif error == "alias":
        data["signal_links"]["IO2"]["to"] = "U1.7"
    elif error == "bad_budget":
        case["max_path_delta_mm"] = float("nan")
    else:
        case["positive"] = ["b_neg"]
    with pytest.raises(ValueError):
        bind(board, data, inventory(board))


@pytest.mark.parametrize("fault", ["open", "dnp", "loop", "zone"])
def test_no_delta_when_geometry_or_population_is_unknown(reversible, fault):
    board, data = reversible
    if fault == "open":
        board.Remove(next(t for t in board.GetTracks() if t.GetNetname() == "NA"))
    elif fault == "dnp":
        board.FindFootprintByReference("D1").SetDNP(True)
    elif fault == "loop":
        track(board, "P", (5, 3), (7, 3))
    else:
        zone = k.ZONE(board)
        zone.SetNet(board.FindNet("P"))
        zone.SetLayer(k.F_Cu)
        board.Add(zone)
    paths, _, issues, _, pairs = bind(board, data, inventory(board))
    case = pairs["A"]
    assert case["status"] == "unmeasured" and case["within_limits"] is None
    assert case["via_delta"] is None and case["path_delta_mm"] is None
    assert case["positive_minus_negative_mm"] is None
    assert any(r["type"] == "pair_path_unmeasured" for r in issues)
    if fault == "open":
        assert not paths["a_input"]["native_continuity"]
        assert any(r["type"] == "intent_open" for r in issues)
    if fault == "dnp":
        assert pairs["B"]["negative"]["branch_trace_mm"] == 2
        assert all(r["native_continuity"] for r in paths.values())


def via_fixture():
    board = k.BOARD()
    net = k.NETINFO_ITEM(board, "S")
    board.Add(net)
    pads = []
    for ref, lid, x in (("J", k.F_Cu, 1), ("U", k.B_Cu, 1.35)):
        fp = k.FOOTPRINT(board)
        fp.SetReference(ref)
        board.Add(fp)
        pads.append(pad(fp, "1", net, (x, 1), lid))
    v = k.PCB_VIA(board)
    v.SetNet(net)
    v.SetLayerPair(k.F_Cu, k.B_Cu)
    v.SetPosition(k.VECTOR2I_MM(1, 1))
    v.SetWidth(600000)
    v.SetDrill(200000)
    board.Add(v)
    return board, v, pads


def test_via_only_requires_two_real_annulus_contacts_and_respects_layer_and_count():
    board, v, pads = via_fixture()
    data = dict(connections=dict(lead=dict(net="S", role="signal", source=["J.1"], sink=["U.1"])))
    paths, _, issues, metrics, _ = bind(board, data, inventory(board))
    assert paths["lead"]["native_continuity"] and not issues
    assert metrics["S"]["via_only"]["contacts"]["B.Cu"]["overlap_mm2"] > 0
    profile = dict(route_limits=dict(S=dict(max_vias=1, allowed_layers=["F.Cu", "B.Cu"])))
    assert not list(_route_limits(board, profile))
    profile["route_limits"]["S"].update(max_vias=0, allowed_layers=["F.Cu"])
    assert {r["type"] for r in _route_limits(board, profile)} == {"max_vias", "allowed_layers"}
    graph = SignalGraph(board, k, [v], pads, {k.F_Cu: 0.02, k.B_Cu: 1.58})
    stations = [graph.contact(p)[0] for p in pads]
    leg = graph.lengths(graph.walk(*stations))
    assert leg["trace_mm"] == 0 and leg["path_mm"] == pytest.approx(1.56) and leg["vias"] == 1
    with pytest.raises(Unmeasured, match="missing_native_copper_depths"):
        SignalGraph(board, k, [v], pads, {})


@pytest.mark.parametrize("fault", ["gap", "drill_only", "same_face"])
def test_no_via_credit_without_both_physical_lands(fault):
    board, via, pads = via_fixture()
    if fault == "gap":
        pads[1].SetPosition(k.VECTOR2I_MM(1.51, 1))
    elif fault == "same_face":
        pads[1].SetLayerSet(pads[0].GetLayerSet())
    else:
        pads[1].SetPosition(via.GetPosition())
        pads[1].SetSize(k.VECTOR2I(60000, 60000))
    assert list(_route_limits(board, dict(critical_nets=["S"]))) == [
        dict(net="S", type="required_route_missing")
    ]


def test_traversed_barrel_can_reverse_the_signed_difference(reversible, monkeypatch):
    board, data = reversible
    entry = next(p for p in board.FindFootprintByReference("D1").Pads() if p.GetNumber() == "3")
    entry.SetPosition(k.VECTOR2I_MM(3.35, 6))
    faces = k.LSET()
    faces.AddLayer(k.B_Cu)
    entry.SetLayerSet(faces)
    via = k.PCB_VIA(board)
    via.SetPosition(k.VECTOR2I_MM(3, 6))
    via.SetLayerPair(k.F_Cu, k.B_Cu)
    via.SetWidth(600000)
    via.SetDrill(200000)
    via.SetNet(board.FindNet("NA"))
    board.Add(via)
    board.BuildConnectivity()
    monkeypatch.setattr(
        "cec_toolkit.signal_paths.foil_depths", lambda board, k: {k.F_Cu: 0.02, k.B_Cu: 1.58}
    )
    _, _, issues, _, pairs = bind(board, data, inventory(board))
    assert pairs["A"]["positive_minus_negative_mm"] == pytest.approx(
        {"trace": 1, "traversed_barrel": -1.56, "path": -0.56}
    )
    assert pairs["A"]["path_delta_mm"] == pytest.approx(0.56)
    assert pairs["A"]["via_delta"] == 1 and pairs["B"]["via_delta"] == 0
    assert pairs["B"]["negative"]["by_net"]["NA"]["off_path"][0][
        "off_path_barrel_mm"
    ] == pytest.approx(1.56)
    assert {r["type"] for r in issues} == {"max_path_mm", "max_via_delta"}


@pytest.mark.parametrize("offset_nm", [1, 9])
def test_native_overlapping_caps_close_a_centerline_rounding_gap(reversible, offset_nm):
    board, data = reversible
    board.Remove(next(t for t in board.GetTracks() if t.GetNetname() == "NA"))
    track(board, "NA", (1, 6), (2, 6))
    other = track(board, "NA", (2, 6), (3, 6))
    other.SetStart(k.VECTOR2I(2000000 + offset_nm, 6000000))
    paths, _, _, metrics, pairs = bind(board, data, inventory(board))
    assert paths["a_input"]["native_continuity"]
    before = pairs["A"]["negative"]["legs"][0]
    assert before["trace_mm"] == pytest.approx(metrics["NA"]["total_mm"], abs=1e-12)
    assert before["path_mm"] == pytest.approx(2 - offset_nm / 1e6, abs=1e-12)
    assert len(before["cap_contacts"]) == 1
    witness = before["cap_contacts"][0]
    assert witness["offset_nm"] == offset_nm and witness["common_copper_mm2"] > 0
    assert set(witness["track_uuids"]) == set(before["route_uuids"])


@pytest.mark.parametrize("fault", ["gap", "different_layer", "different_net", "competing_tip"])
def test_endpoint_proximity_does_not_establish_a_unique_route(reversible, fault):
    board, _ = reversible
    a = track(board, "NA", (1, 15), (2, 15))
    b = track(board, "N" if fault == "different_net" else "NA", (2.0005, 15), (3, 15))
    native = [a, b]
    if fault == "gap":
        a.SetWidth(200)
        b.SetWidth(200)
    if fault == "different_layer":
        b.SetLayer(k.B_Cu)
    if fault == "competing_tip":
        native.append(track(board, "NA", (2, 15.0005), (2, 16)))
    with pytest.raises(Unmeasured, match="disconnected_centerlines"):
        SignalGraph(board, k, native, [], {})


@pytest.mark.parametrize("fault", [None, "branch", "leaves_land"])
def test_intermediate_stations_on_one_pad_to_via_escape_must_be_unique_and_bounded(fault):
    board, v, pads = via_fixture()
    v.SetPosition(k.VECTOR2I_MM(1.44, 1))
    pads[1].SetPosition(v.GetPosition())
    middle = (1.28, 1.5 if fault == "leaves_land" else 1)
    items = [
        v,
        track(board, "S", (1, 1), (1.16, 1)),
        track(board, "S", (1.16, 1), middle),
        track(board, "S", middle, (1.44, 1)),
    ]
    if fault == "branch":
        items.append(track(board, "S", middle, (1.28, 2)))
    g = SignalGraph(board, k, items, pads, {k.F_Cu: 0.02, k.B_Cu: 1.58})
    if fault:
        with pytest.raises(Unmeasured, match="ambiguous_pad_access"):
            g.contact(pads[0])
        return
    pos, contact = g.contact(pads[0])
    assert contact["method"] == "unbranched_land_escape"
    assert contact["via_uuid"] == v.m_Uuid.AsString()
    assert len(contact["track_uuids"]) == 3
    path = g.walk(pos, g.contact(pads[1])[0])
    assert g.lengths(path)["trace_mm"] == pytest.approx(0.44)
