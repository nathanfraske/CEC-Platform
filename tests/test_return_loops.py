"""Closed circuit witnesses, native split-plane replays and magnetic energy checks."""

import json
import math
import sys
from types import SimpleNamespace

import numpy as np
import pcbnew as k
import pytest
from shapely import LineString, Point, box

import cec_swig_guard
from cec_toolkit.design import compile_design
from cec_toolkit.loop_inductance import inductance, polyline, rectangle_gmd
from cec_toolkit.return_loops import main
from cec_toolkit.return_mesh import _contact_station
from cec_toolkit.signal_graph import Unmeasured

cec_swig_guard.pin()


def test_offset_cap_landing_one_ulp_outside_eroded_sheet():
    sheet = box(79, 79, 80, 80)
    contact = sheet.intersection(box(78.8, 79.1, 79.2, 79.6))
    p = Point(math.nextafter(79.0, 78.0), 79.385)
    landing = _contact_station(p, contact, sheet)
    assert contact.contains(landing) and sheet.contains(landing)
    assert 0 < p.distance(landing) <= 2e-6
    assert _contact_station(landing, contact, sheet) is landing


def test_landing_cannot_borrow_another_island_or_close_a_real_gap():
    # The patch nearest the cap is too narrow to inset. A different patch
    # is within 2 nm, but it must not provide the substitute landing.
    a = box(79, 79, 79.0000002, 80)
    b = box(79.0000004, 79, 80, 80)
    pair = a.union(b)
    with pytest.raises(Unmeasured, match="ground_launch_not_resolved"):
        _contact_station(Point(math.nextafter(79.0, 78.0), 79.3), pair, pair)
    with pytest.raises(Unmeasured, match="ground_launch_not_resolved"):
        _contact_station(Point(79, 79.3), b, b)


@pytest.mark.parametrize("capped", [False, True])
def test_inset_still_requires_cap_and_records_adjustment(monkeypatch, capped):
    import shapely.ops as ops
    from shapely import STRtree

    import cec_drill_margin
    import cec_toolkit.return_mesh as mesh

    nearest = ops.nearest_points
    center = Point(78.95, 79.3)
    miss = Point(math.nextafter(79.0, 78.0), 79.3)
    monkeypatch.setattr(
        ops, "nearest_points", lambda p, q: (p, miss) if p.equals(center) else nearest(p, q)
    )
    monkeypatch.setattr(mesh, "_shape", lambda *_: box(78.8, 79.1, 79.2, 79.6))
    monkeypatch.setattr(cec_drill_margin, "_finish", lambda *_: {"capped": capped})
    pad = SimpleNamespace(GetPosition=lambda: SimpleNamespace(x=78950000, y=79300000))
    via = SimpleNamespace(GetNetname=lambda: "GND", FlashLayer=lambda _: True)
    copper = SimpleNamespace(
        domain=box(0, 0, 100, 100),
        net="GND",
        layers={0: "F.Cu"},
        holes=STRtree([center.buffer(0.02)]),
        drills=[via],
        k=SimpleNamespace(PCB_VIA=SimpleNamespace),
        settings=None,
    )
    adjustments = []
    sheet = box(79, 79, 80, 80)
    if not capped:
        with pytest.raises(Unmeasured, match="uncertain_ground_pad_cap"):
            mesh._terminal(pad, 0, sheet, copper, adjustments)
        assert not adjustments
    else:
        point = mesh._terminal(pad, 0, sheet, copper, adjustments)
        assert sheet.contains(Point(point))
        assert 0 < adjustments[0]["inset_displacement_mm"] <= 2e-6


def _fixture(
    tmp_path,
    *,
    split=False,
    bridge=False,
    stack=True,
    slot=False,
    cut=False,
    series=None,
    drill=False,
    endpoint_dnp=False,
):
    b = k.BOARD()
    b.SetCopperLayerCount(4)
    point = k.VECTOR2I_MM

    def outline(p, q):
        item = k.PCB_SHAPE(b)
        item.SetShape(k.SHAPE_T_RECT)
        item.SetLayer(k.Edge_Cuts)
        item.SetStart(point(*p))
        item.SetEnd(point(*q))
        b.Add(item)

    outline((0, 0), (20, 12))
    if slot:
        outline((9, 5.45), (11, 6.6))

    def net(name):
        n = k.NETINFO_ITEM(b, name)
        b.Add(n)
        return n

    sig = net("S")
    ret = net("R")
    after = net("S2") if series else sig

    def trace(n, a, z):
        t = k.PCB_TRACK(b)
        t.SetStart(point(*a))
        t.SetEnd(point(*z))
        t.SetLayer(k.F_Cu)
        t.SetNet(n)
        t.SetWidth(160000)
        b.Add(t)

    for ref, x in (("TX", 3), ("RX", 17)):
        fp = k.FOOTPRINT(b)
        fp.SetReference(ref)
        fp.SetDNP(endpoint_dnp and ref == "RX")
        fp.SetFPID(k.LIB_ID("fixture", "test"))
        b.Add(fp)
        for num, n, y in (("1", sig if ref == "TX" else after, 5), ("2", ret, 6)):
            p = k.PAD(fp)
            p.SetNumber(num)
            p.SetAttribute(k.PAD_ATTRIB_SMD)
            p.SetShape(k.PAD_SHAPE_RECT)
            p.SetSize(point(0.6, 0.6))
            p.SetPosition(point(x, y))
            p.SetLayerSet(k.LSET.FrontMask())
            p.SetNet(n)
            fp.Add(p)
        via = k.PCB_VIA(b)
        via.SetPosition(point(x, 7))
        via.SetLayerPair(k.F_Cu, k.B_Cu)
        via.SetViaType(k.VIATYPE_THROUGH)
        via.SetWidth(600000)
        via.SetDrill(250000)
        via.SetNet(ret)
        b.Add(via)
        trace(ret, (x, 6), (x, 7))
    points = (
        [(3, 5), (17, 5)]
        if not cut
        else [(3, 5), (9, 5), (9, 3), (7, 3), (7, 6), (12, 6), (12, 5), (17, 5)]
    )
    if series:
        fp = k.FOOTPRINT(b)
        fp.SetReference("C7")
        fp.SetValue("100n")
        fp.SetDNP(series == "dnp")
        fp.SetFPID(k.LIB_ID("fixture", "coupler"))
        b.Add(fp)
        for num, n, x in (("1", sig, 9.5), ("2", after, 10.5)):
            pad = k.PAD(fp)
            pad.SetNumber(num)
            pad.SetAttribute(k.PAD_ATTRIB_SMD)
            pad.SetShape(k.PAD_SHAPE_RECT)
            pad.SetSize(point(0.6, 0.6))
            pad.SetPosition(point(x, 5))
            pad.SetLayerSet(k.LSET.FrontMask())
            pad.SetNet(n)
            fp.Add(pad)
        points = [(3, 5), (9.5, 5)]
        trace(after, (10.5, 5), (17, 5))
    if drill:
        fp = k.FOOTPRINT(b)
        fp.SetReference("H1")
        b.Add(fp)
        p = k.PAD(fp)
        p.SetAttribute(k.PAD_ATTRIB_NPTH)
        p.SetDrillSize(point(0.5, 0.5))
        p.SetSize(point(0.5, 0.5))
        p.SetPosition(point(10, 5))
        fp.Add(p)
    for a, z in zip(points, points[1:]):
        trace(sig, a, z)

    def fill(layer, x1, x2):
        zone = k.ZONE(b)
        zone.SetLayer(layer)
        zone.SetNet(ret)
        zone.SetPadConnection(k.ZONE_CONNECTION_FULL)
        zone.SetMinThickness(150000)
        zone.SetLocalClearance(200000)
        zone.SetIslandRemovalMode(k.ISLAND_REMOVAL_MODE_NEVER)
        zone.Outline().NewOutline()
        for x, y in [(x1, 1), (x2, 1), (x2, 11), (x1, 11)]:
            zone.Outline().Append(point(x, y))
        b.Add(zone)

    if split:
        fill(k.In1_Cu, 1, 9)
        fill(k.In1_Cu, 11, 19)
    else:
        fill(k.In1_Cu, 1, 19)
    if bridge:
        fill(k.In2_Cu, 1, 19)
    b.BuildConnectivity()
    k.ZONE_FILLER(b).Fill(b.Zones())
    path = tmp_path / "loop.kicad_pcb"
    assert k.SaveBoard(str(path), b)
    layers = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
    if stack:
        rows = [f'(layer "{name}" (type "copper") (thickness 0.035))' for name in layers]
        sep = '(layer "dielectric 1" (type "prepreg") (thickness 0.2) (material "FR4") (epsilon_r 4.2))'
        native = path.read_text()
        assert "(stackup" not in native
        path.write_text(native.replace("(setup", "(setup\n(stackup " + sep.join(rows) + ")", 1))
    launch = dict(points_mm=[], radius_mm=0.025, basis="Straight test links outside the PCB model")
    data = dict(
        format="cec.pcb-intent.v1",
        design="coupon",
        scope="TX to RX",
        basis="geometry test",
        stack=layers,
        connections=dict(line=dict(net="S", role="signal", source=["TX.1"], sink=["RX.1"])),
        returns=dict(
            references={"F.Cu": [dict(layer="In1.Cu", net="R"), dict(layer="In2.Cu", net="R")]},
            anchors=dict(R=["TX.2", "RX.2"]),
            max_via_distance_mm=1.2,
            max_reference_gap_mm=0.15,
        ),
        route_limits=dict(S=dict(allowed_layers=["F.Cu"], max_vias=0, max_total_length_mm=20)),
        return_loops=dict(
            line=dict(
                return_net="R",
                source_return="TX.2",
                sink_return="RX.2",
                source_closure=launch,
                sink_closure=launch,
                corridor_mm=3,
            )
        ),
    )
    if series:
        data["components"] = {"C7": "100n"}
        data["connections"]["line"]["sink"] = ["C7.1"]
        data["connections"]["out"] = dict(net="S2", role="signal", source=["C7.2"], sink=["RX.1"])
        data["route_limits"]["S2"] = data["route_limits"]["S"]
        data["signal_links"] = {
            "coupler": {"from": "C7.1", "to": "C7.2", "basis": "Conditional fitted AC transfer"}
        }
        loop = data["return_loops"]["line"]
        loop["steps"] = ["line", {"link": "coupler"}, "out"]
        if series != "omitted":
            loop["link_models"] = {"coupler": dict(launch, points_mm=[[10, 5, -0.2]])}
    return path, data


def run(path, data):
    (path.parent / "pcb-intent.json").write_text(json.dumps(data))
    initial = path.read_bytes()
    report = compile_design(path, path.parent)
    assert initial == path.read_bytes()
    return report["return_loops"]["line"], report["issues"]


@pytest.mark.parametrize("split,bridge", [(False, False), (True, True)])
def test_physical_foil_transfer_and_inductance(tmp_path, split, bridge):
    path, data = _fixture(tmp_path, split=split, bridge=bridge)
    data["return_loops"]["line"]["max_loop_nH"] = 1
    result, issues = run(path, data)
    assert result["status"] == "modeled", result.get("reason")
    assert result["ground_path_verified"] and result["native_ground_continuity"]
    assert result["ground"]["planar_width_verified"] and result["mesh_check"]["same_transfers"]
    assert result["ground"]["mesh_nodes"] > result["coarse_ground"]["mesh_nodes"]
    assert result["ground"]["layers_used"] == ["F.Cu", "In2.Cu" if bridge else "In1.Cu"]
    assert len(result["ground"]["via_transitions"]) == 2
    assert result["total_loop_nH"] > 1 and result["converged"]
    matrix = result["quadrature"][-1]
    assert matrix["signed_cross_terms_nH"] < 0
    assert np.sum(matrix["partial_matrix_nH"]) == pytest.approx(result["total_loop_nH"])
    assert any(r["type"] == "max_loop_nH" for r in issues)
    segments = result["segments"]
    assert segments[-1]["b"] == segments[0]["a"]
    assert all(a["b"] == b["a"] for a, b in zip(segments, segments[1:]))
    assert not result["release_authority"]


@pytest.mark.parametrize(
    "fault,reason",
    [
        ("split", "native_ground_open"),
        ("dnp", "unpopulated_endpoint:sink"),
        ("missing", "missing_launch_closure"),
        ("closure", "missing_launch_closure"),
        ("stack", "missing_copper_stack"),
        ("cut", "ambiguous_planar_shortcut:S"),
        ("resolution", "loop_quadrature_not_converged"),
        ("width", "unreachable_ground_terminal"),
    ],
)
def test_no_total_without_an_entire_modeled_loop(tmp_path, fault, reason):
    path, data = _fixture(
        tmp_path,
        split=fault == "split",
        stack=fault != "stack",
        cut=fault == "cut",
        endpoint_dnp=fault == "dnp",
    )
    spec = data["return_loops"]["line"]
    if fault == "missing":
        del spec["source_closure"]
    if fault == "closure":
        del spec["sink_closure"]
    if fault == "resolution":
        spec["tolerance_fraction"] = 1.0e-14
    if fault == "width":
        spec["return_width_mm"] = 0.9
    row, issues = run(path, data)
    assert row["status"] == "unmeasured" and row["reason"] == reason
    assert row["total_loop_nH"] is None and not row["converged"]
    assert "within_limit" not in row and any(x["type"] == "return_loop_unmeasured" for x in issues)
    if fault in ("missing", "closure"):
        assert row["ground_path_verified"] and "quadrature" not in row


def test_invalid_reversed_launch_and_nonfinite_closure_are_refused(tmp_path):
    path, data = _fixture(tmp_path)
    spec = data["return_loops"]["line"]
    spec["source_return"] = "RX.2"
    with pytest.raises(ValueError, match="endpoint component"):
        run(path, data)
    spec["source_return"] = "TX.2"
    spec["sink_closure"]["points_mm"] = [[1, 2, float("inf")]]
    with pytest.raises(ValueError, match="XYZ"):
        run(path, data)


@pytest.mark.parametrize("levels", [2, 3])
def test_standalone_saved_slot_cannot_be_crossed(tmp_path, monkeypatch, levels):
    path, data = _fixture(tmp_path, slot=True)
    src = tmp_path / "check.json"
    out = tmp_path / "out.json"
    src.write_text(json.dumps({key: data[key] for key in ("connections", "return_loops")}))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "return_loops",
            "--board",
            str(path),
            "--profile",
            str(src),
            "--output",
            str(out),
            "--mesh-levels",
            str(levels),
        ],
    )
    main()
    report = json.loads(out.read_text())
    assert report["minimum_mesh_levels"] == levels
    row = report["return_loops"]["line"]
    runs = row["mesh_runs"]
    assert len(runs) == levels
    assert [r["ground"]["edge_stations"] for r in runs] == [1, 3, 5][:levels]
    assert row["ground"]["projection_step_mm"] <= 0.2 / 2 ** (levels - 1)
    assert row["ground_path_verified"]
    for run in runs:
        for seg in run["return_segments"]:
            if seg["a"][:2] != seg["b"][:2]:
                line = LineString([seg["a"][:2], seg["b"][:2]])
                assert line.disjoint(box(9, 5.45, 11, 6.6))
    if levels == 2:
        assert row["total_loop_nH"] == runs[-1]["estimate_nH"] > 0
    else:
        # The third mesh reveals cumulative drift despite identical transfers.
        assert row["mesh_check"]["same_transfers"]
        assert row["mesh_check"]["relative_length_change"] > row["settings"]["tolerance_fraction"]
        assert row["reason"] == "return_mesh_not_converged" and row["total_loop_nH"] is None


def test_neumann_circle_scale_and_convergence():
    # Uniform-current thin circular wire, R >> a, free space.
    r, a = 5.0, 0.05
    phi = np.arange(240) * math.tau / 240
    points = [(r * math.cos(t), r * math.sin(t), 0) for t in phi]
    coil = polyline(points + [points[0]], a * math.exp(-0.25), "signal", "ring")
    result = inductance(coil, 0.01)
    expected = 0.4 * math.pi * r * (math.log(8 * r / a) - 1.75)
    assert result["total_loop_nH"] == pytest.approx(expected, rel=0.002)
    assert rectangle_gmd(1, 1) == pytest.approx(0.44705, rel=0.0001)
    with pytest.raises(Unmeasured, match="not_closed"):
        inductance(coil[:-1], 0.01)


@pytest.mark.parametrize("case", ["modeled", "omitted", "dnp", "wrong_pin", "reversed"])
def test_declared_series_body_is_conditional(tmp_path, case):
    path, data = _fixture(tmp_path, series=case)
    if case in ("wrong_pin", "reversed"):
        if case == "wrong_pin":
            data["signal_links"]["coupler"]["from"] = "RX.1"
        else:
            data["return_loops"]["line"]["steps"].reverse()
        with pytest.raises(ValueError, match="distinct pins|entry does not meet"):
            run(path, data)
        return
    loop, issues = run(path, data)
    assert loop["conditional_on_population"] and not loop["mixed_mode"]
    if case == "modeled":
        assert loop["status"] == "modeled" and loop["total_loop_nH"] > 0
        assert loop["series_links"][0]["ref"] == "C7"
        assert [leg["net"] for leg in loop["signal"]] == ["S", "S2"]
        assert sum(s["part"] == "series:coupler" for s in loop["segments"]) == 2
        assert "series:coupler" in loop["quadrature"][-1]["parts"]
    else:
        assert loop["total_loop_nH"] is None
        assert loop["reason"] == (
            "missing_series_geometry:coupler"
            if case == "omitted"
            else "unpopulated_signal_link:coupler"
        )
        assert any(item["type"] == "return_loop_unmeasured" for item in issues)


def test_foreign_drill_invalidates_forward_axis(tmp_path):
    path, data = _fixture(tmp_path, drill=True)
    row, _ = run(path, data)
    assert row["total_loop_nH"] is None and row["reason"] == "signal_crosses_drill"


@pytest.mark.parametrize("levels", [2, 3])
def test_changed_transfer_with_stable_value_is_not_a_convergence_proof(
    tmp_path, monkeypatch, levels
):
    from cec_toolkit import return_loops

    path, data = _fixture(tmp_path)
    data["return_loops"]["line"]["mesh_levels"] = levels
    original = return_loops.path

    def changed(*args, **kwargs):
        pieces, report = original(*args, **kwargs)
        if kwargs.get("refine") == 1:
            report["via_transitions"][0]["uuid"] = "another"
        return pieces, report

    monkeypatch.setattr(return_loops, "path", changed)
    row, _ = run(path, data)
    assert not row["mesh_check"]["same_transfers"] and row["total_loop_nH"] is None
    if levels == 3:
        assert [c["same_transfers"] for c in row["mesh_comparisons"]] == [False, True, False]
        assert row["ground"]["via_transitions"] == row["coarse_ground"]["via_transitions"]
    assert row["reason"] == "return_mesh_not_converged" and not row["converged"]


def test_board_intent_and_bulk_receive_use_the_captured_loop(tmp_path):
    from pathlib import Path
    from cec_toolkit.runtime import invoke
    from cec_toolkit.paths import sha

    project = tmp_path / "inputs"
    project.mkdir()
    path, data = _fixture(project, split=True, bridge=True, series="modeled")
    data["return_loops"]["line"].update(max_loop_nH=1, mesh_levels=3)
    intent = project / "pcb-intent.json"
    intent.write_text(json.dumps(data))
    original = sha(path)

    def call(name, **args):
        response = invoke(name, args, tmp_path)
        assert response["ok"], str(response)[:1100]
        return response

    direct = call("board_return_loops", board=str(path), profile=str(intent))
    assert direct["summary"]["board_sha256"] == original
    assert direct["summary"]["status_counts"] == {"modeled": 1}
    assert direct["summary"]["summary"]["over_limit"] == ["line"]
    view = call("board_intent", board=str(path))
    assert view["design_intent"]["return_loops"] == {"line": "modeled"}
    start = call("bulk_begin", board=str(path), intent="Closed return integration")
    intent.write_text("{}")
    report = call("bulk_receive", session=start["session"])
    record = json.loads(Path(report["design_intent"]["report"]).read_text())
    assert sha(path) == original
    assert record["board_sha256"] == report["checked_board_sha256"]
    loop = record["return_loops"]["line"]
    assert loop["within_limit"] is False and len(loop["mesh_runs"]) == 3
    assert loop["budget_comparison_nH"] == max(r["estimate_nH"] for r in loop["mesh_runs"])
    queue = json.loads(Path(report["repair_queue"]["report"]).read_text())
    assert any(r["rule"] == "max_loop_nH" for r in queue["rows"])


@pytest.mark.parametrize("bad", [1, 4, True, 3.0, "3"])
def test_invalid_mesh_level_is_rejected(tmp_path, bad):
    path, data = _fixture(tmp_path)
    data["return_loops"]["line"]["mesh_levels"] = bad
    with pytest.raises(ValueError, match="mesh_levels"):
        run(path, data)


def test_failure_on_last_mesh_withholds_earlier_results(tmp_path, monkeypatch):
    from cec_toolkit import return_loops

    path, data = _fixture(tmp_path)
    data["return_loops"]["line"].update(mesh_levels=3, max_loop_nH=1)
    original = return_loops.path

    def limited(*args, **kwargs):
        if kwargs["refine"] == 2:
            raise Unmeasured("return_mesh_budget")
        return original(*args, **kwargs)

    monkeypatch.setattr(return_loops, "path", limited)
    row, issues = run(path, data)
    assert row["reason"] == "return_mesh_budget" and row["failed_level"] == 3
    assert len(row["mesh_runs"]) == 2 and row["total_loop_nH"] is None
    assert not row["converged"] and "within_limit" not in row
    assert any(item["type"] == "return_loop_unmeasured" for item in issues)


def test_coincident_projection_stations_do_not_add_a_spurious_return_loop():
    from cec_toolkit.return_mesh import _simplify

    sheet = box(0, 0, 10, 10)
    a, b, c, d = (1, 1), (2, 3), (3, 2), (5, 5)
    assert _simplify(sheet, sheet, [a, b, c, b, d], 0.06) == [a, b, d]
