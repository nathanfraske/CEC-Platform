"""Shared arc and copper-cut regressions on native, synthetic geometry."""

import math
import time
from unittest.mock import patch

import pcbnew as k
import pytest
import shapely

import cec_kelvin_copper_cut as cut
import cec_thermal_faces as faces
import cec_thermal_raster_topology as topology
from cec_arc_copper import arc_bounds
from test_kelvin_copper_cut import audit, native_board_fixture, track
from test_thermal_raster_topology import _board, _select


def stroke(board, points, width):
    arc = k.PCB_ARC(board)
    arc.SetLayer(k.B_Cu)
    for method, point in zip((arc.SetStart, arc.SetMid, arc.SetEnd), points):
        method(k.VECTOR2I(*point))
    arc.SetWidth(width)
    board.Add(arc)
    return arc


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("radius,width", [(14400, 190000), (500000, 180000)])
def test_round_stroke_encloses_analytic_circle_in_both_directions(reverse, radius, width):
    board = k.BOARD()
    points = [(radius, 0), (0, radius), (-radius, 0)]
    arc = stroke(board, points[::-1] if reverse else points, width)
    bounds, proof = arc_bounds(arc)
    assert bounds[True].covers(bounds[False])
    assert 0 < proof["radial_guard_nm"] <= 1000
    # Compare against independently sampled round disks on the analytic path.
    for i in range(65):
        angle = i * math.pi / 64
        p = shapely.Point(radius * math.cos(angle), radius * math.sin(angle))
        assert bounds[True].covers(p.buffer(width / 2, quad_segs=128))
        assert bounds[False].covers(p.buffer(width / 2 - 1100, quad_segs=128))
    if radius > width / 2:
        assert not bounds[True].intersects(shapely.Point(0, 0))
    else:
        assert bounds[False].contains(shapely.Point(0, 0))
    with pytest.raises(ValueError, match="arc_vertex_budget"):
        arc_bounds(arc, max_vertices=1)


@pytest.mark.parametrize("refusal", ["invalid_native_polygon", "native_copper_bounds_not_nested"])
def test_only_arc_enclosure_errors_can_use_the_new_proof(refusal):
    board = k.BOARD()
    arc = stroke(board, [(25401, 45788), (30066, 48905), (35569, 50000)], 190000)
    work = cut._Work(time.monotonic() + 10)
    with patch.object(cut, "_poly", side_effect=cut.Unknown(refusal)):
        lower = cut._shape(arc, k.B_Cu, False, work)
        assert cut._shape(arc, k.B_Cu, True, work).covers(lower)
        assert work.arc_envelopes[0]["native_refusal"] == refusal
        assert work.vertices == work.arc_envelopes[0]["vertices"]
        with pytest.raises(cut.Unknown, match=refusal):
            cut._shape(k.PCB_TRACK(board), k.B_Cu, True, work)
    with patch.object(cut, "_poly", side_effect=cut.Unknown("copper_cut_deadline_exhausted")):
        with pytest.raises(cut.Unknown, match="deadline"):
            cut._shape(arc, k.B_Cu, False, cut._Work(time.monotonic() + 10))


def test_invalid_arc_polygon_reconstructed_for_sheet_and_invalid_track_refused():
    board = k.BOARD()
    arc = stroke(board, [(25401, 45788), (30066, 48905), (35569, 50000)], 190000)
    malformed = shapely.Polygon([(0, 0), (1, 1), (1, 0), (0, 1)])
    evidence = []

    def metal():
        return faces.conductors(
            board, {k.B_Cu: "B.Cu"}, {arc.GetNetname()}, True, lambda: None, arc_evidence=evidence
        )

    with patch("cec_assembly_envelope.polygon_from_native", return_value=malformed):
        shape = metal()[arc.GetNetname(), "B.Cu"]
        assert shape.is_valid and 0.027 < shape.area < 0.032
        assert evidence[0]["uuid"] == arc.m_Uuid.AsString()
        assert evidence[0]["envelope"] == "lower"
        t = k.PCB_TRACK(board)
        t.SetLayer(k.B_Cu)
        t.SetStart(k.VECTOR2I_MM(0, 0))
        t.SetEnd(k.VECTOR2I_MM(2, 0))
        t.SetWidth(200000)
        board.Add(t)
        with pytest.raises(ValueError, match="invalid_native_conductor"):
            metal()


def test_scan_budget_is_independent_and_culling_preserves_foreign_holes(tmp_path):
    fixture = native_board_fixture(tmp_path / "scan.kicad_pcb")
    board = fixture[0]
    other = k.NETINFO_ITEM(board, "OTHER")
    board.Add(other)
    for i in range(257):
        v = k.PCB_VIA(board)
        v.SetPosition(k.VECTOR2I_MM(10 + (i % 30), 10 + (i // 30)))
        v.SetLayerPair(k.F_Cu, k.B_Cu)
        v.SetDrill(200000)
        v.SetWidth(500000)
        v.SetNet(other)
        board.Add(v)
    # A foreign bore wider than the sense trace severs the baseline. Losing
    # it during net filtering would allow a spurious positive certificate.
    isolated = audit(fixture)
    assert isolated["ok"] is True and isolated["drills_retained"] < isolated["drills_scanned"]
    v.SetPosition(k.VECTOR2I_MM(90.08, 76))
    v.SetDrill(500000)
    result = audit(fixture)
    assert result["drills_retained"] == isolated["drills_retained"] + 1
    assert result["ok"] is None and not result["complete"]
    with patch.object(cut, "_local_drills", side_effect=lambda items, zones, drills, *_: drills):
        assert audit(fixture)["reason"] == result["reason"]
    with patch.object(cut, "MAX_BOARD_ITEMS", 10):
        assert audit(fixture)["reason"] == "copper_cut_inventory_budget_exhausted"


def test_large_unrelated_route_inventory_never_bypasses_net_bound(tmp_path):
    fixture = native_board_fixture(tmp_path / "scope.kicad_pcb")
    board = fixture[0]
    net = k.NETINFO_ITEM(board, "FOREIGN")
    board.Add(net)
    with patch.object(cut, "MAX_ITEMS", 64):
        for i in range(70):
            t = track(board, (1 + i, 1), (1 + i, 2))
            t.SetNet(net)
        assert audit(fixture)["ok"] is True
        with patch.object(cut, "MAX_NET_ITEMS", 2):
            assert audit(fixture)["reason"] == "copper_cut_net_budget_exhausted"


def test_refused_recovery_retains_lost_terminal_evidence():
    board, *_ = _board()
    with patch.object(
        topology, "_recovery_witnesses", side_effect=topology.PreflightRefusal("proof_budget")
    ):
        report = _select(board)
    assert not report["complete"] and report["refusal"] == "proof_budget"
    lost = report["unresolved_mesh"]
    assert lost["net"] == "RENAMED_NATIVE_RAIL" and lost["pitch_mm"] == 0.25
    assert all(t["unmatched_components"] for t in lost["terminals"])
    assert not report["added_graph_shortcuts"]
