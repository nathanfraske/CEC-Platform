"""Exercise the public bend report on native pads, vias, tees and arcs."""

import hashlib
import json
import math
from pathlib import Path

import pytest

from cec_toolkit.observations import bends
from cec_toolkit.runtime import invoke


def test_bend_audit_includes_the_shoved_neighbor(tmp_path):
    k = pytest.importorskip("pcbnew")
    board = k.BOARD()

    def xy(pos):
        return k.VECTOR2I(*(k.FromMM(value) for value in pos))

    def trace(net, start, end, mid=None):
        item = k.PCB_TRACK(board) if mid is None else k.PCB_ARC(board)
        item.SetStart(xy(start))
        if mid is not None:
            item.SetMid(xy(mid))
        item.SetEnd(xy(end))
        item.SetWidth(k.FromMM(0.16))
        item.SetLayer(k.F_Cu)
        item.SetNet(net)
        board.Add(item)
        return item

    clock, data, legacy = (k.NETINFO_ITEM(board, name) for name in ("CK1", "DQ32", "LEGACY"))
    for net in (clock, data, legacy):
        board.Add(net)
    trace(clock, (1, 2), (5, 2))
    trace(data, (1, 6), (2, 7), mid=(1 + math.sqrt(0.5), 7 - math.sqrt(0.5)))
    tail = trace(data, (2, 7), (2, 9))
    trace(legacy, (10, 10), (12, 10))
    trace(legacy, (12, 10), (12, 12))

    baseline, revised = tmp_path / "baseline.kicad_pcb", tmp_path / "revised.kicad_pcb"
    assert k.SaveBoard(str(baseline), board)
    tail.SetEnd(xy((4, 8)))  # The shove kept the UUID but broke tangency to the arc.
    assert k.SaveBoard(str(revised), board)
    args = {"board": str(revised), "net_regex": "^CK1$", "threshold_deg": 45}
    old_scope = invoke("route_bends", args, tmp_path)
    assert old_scope["ok"] and old_scope["abrupt"] == 0
    measured = invoke("route_bends", {**args, "baseline_board": str(baseline)}, tmp_path)
    assert measured["ok"] and measured["abrupt"] == 1
    detail = json.loads((Path(measured["directory"]) / "bends.json").read_text())
    assert detail["changed_nets"] == ["DQ32"]
    assert detail["bends"][0]["net"] == "DQ32"
    assert detail["bends"][0]["turn_deg"] == pytest.approx(63.43495, abs=0.002)


def test_native_departure_geometry(tmp_path):
    k = pytest.importorskip("pcbnew")
    board = k.BOARD()
    board.SetCopperLayerCount(4)
    net = k.NETINFO_ITEM(board, "SIG")
    board.Add(net)

    def xy(x, y):
        return k.VECTOR2I(k.FromMM(x), k.FromMM(y))

    def copper(start, end, layer=k.F_Cu, mid=None):
        item = k.PCB_TRACK(board) if mid is None else k.PCB_ARC(board)
        item.SetStart(xy(*start))
        if mid is not None:
            item.SetMid(xy(*mid))
        item.SetEnd(xy(*end))
        item.SetLayer(layer)
        item.SetWidth(k.FromMM(0.2))
        item.SetNet(net)
        board.Add(item)

    fp = k.FOOTPRINT(board)
    fp.SetReference("U1")
    board.Add(fp)
    pad = k.PAD(fp)
    pad.SetNumber("1")
    pad.SetAttribute(k.PAD_ATTRIB_SMD)
    pad.SetLayerSet(k.LSET.FrontMask())
    pad.SetShape(k.PAD_SHAPE_CIRCLE)
    pad.SetSize(xy(1, 1))
    pad.SetPosition(xy(5, 5))
    pad.SetNet(net)
    fp.Add(pad)
    # Two distinct attachment positions on a single land and one internal link.
    copper((5, 5), (9, 5))
    copper((5, 5), (5, 5.1))
    copper((5, 5.1), (8, 6.1))

    via = k.PCB_VIA(board)
    via.SetPosition(xy(15, 5))
    via.SetWidth(k.FromMM(0.6))
    via.SetDrill(k.FromMM(0.3))
    via.SetLayerPair(k.F_Cu, k.B_Cu)
    via.SetNet(net)
    board.Add(via)
    copper((13, 5), (15, 5))
    copper((15, 5), (17, 5))
    copper((15, 5), (15, 8), k.B_Cu)

    # A branch ends at the interior of one continuous native straight.
    copper((20, 5), (24, 5))
    copper((22, 7), (22, 5))
    # A branch meets the middle of a continuous semicircle at its apex.
    copper((30, 5), (34, 5), mid=(32, 7))
    copper((32, 9), (32, 7))
    # Straight, quarter circle and straight with tangent free joins.
    copper((40, 5), (41, 5))
    copper((41, 5), (42, 6), mid=(41 + math.sqrt(0.5), 6 - math.sqrt(0.5)))
    copper((42, 6), (42, 8))

    board.BuildConnectivity()
    path = tmp_path / "departures.kicad_pcb"
    k.SaveBoard(str(path), board)
    result = bends(tmp_path, {"board": str(path), "net_regex": "^SIG$"}, tmp_path)
    detail = json.loads((tmp_path / "bends.json").read_text())
    assert result["board_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert not detail["bends"]
    assert result["departure_groups"] == 4
    assert result["counts"]["branch"] == 2
    assert result["acute_departures"] == 1
    pad_exit = next(row for row in detail["departures"] if row["kind"] == "pad")
    assert pad_exit["contact"] == "U1.1" and pad_exit["arms"] == 2
    assert pad_exit["min_departure_deg"] == pytest.approx(
        math.degrees(math.atan(1 / 3)), abs=0.00001
    )
    via_exit = next(row for row in detail["departures"] if row["kind"] == "via")
    assert via_exit["uuid"] == via.m_Uuid.AsString()
    assert pad_exit["uuid"] == pad.m_Uuid.AsString()
    assert (via_exit["layer"], via_exit["arms"], via_exit["min_departure_deg"]) == ("F.Cu", 2, 180)
    tees = [row for row in detail["departures"] if row["kind"] == "branch"]
    assert all(row["uuid"] is None for row in tees)
    assert [row["arms"] for row in tees] == [3, 3]
    assert all(row["min_departure_deg"] == 90 for row in tees)
    assert (
        bends(tmp_path, {"board": str(path), "departure_review_deg": 10}, tmp_path)[
            "acute_departures"
        ]
        == 0
    )
    assert (
        bends(tmp_path, {"board": str(path), "net_regex": "^OTHER$"}, tmp_path)["departure_groups"]
        == 0
    )


@pytest.mark.parametrize("tip,sign", [([3, 2], 1), ([3, -2], -1)])
def test_concentric_arcs_use_one_center_and_native_units(tip, sign):
    from cec_toolkit.curves import make_corner
    import numpy as np

    k = pytest.importorskip("pcbnew")
    from cec_timed_copper import native

    spec = dict(
        name="pair",
        points_mm=[[0, 0], [3, 0], tip],
        nets=["P", "N"],
        layer="F.Cu",
        width_mm=0.12,
        pitch_mm=0.24,
        radius_mm=1,
    )
    corner = make_corner(spec)
    assert corner["turn_deg"] == pytest.approx(sign * 90)
    assert corner["trim_mm"] == pytest.approx(1)
    assert corner["edge_gap_mm"] == pytest.approx(0.12)
    assert abs(corner["lanes"][0]["length_mm"] - corner["lanes"][1]["length_mm"]) == pytest.approx(
        0.24 * math.pi / 2
    )
    board = k.BOARD()
    for lane in corner["lanes"]:
        net = k.NETINFO_ITEM(board, lane["net"])
        board.Add(net)
        line_in, arc, line_out = [native(board, lane["net"], r) for r in lane["records"]]
        assert line_in.GetEnd() == arc.GetStart() and arc.GetEnd() == line_out.GetStart()
        assert arc.GetWidth() == 120000
        center = arc.GetCenter()
        assert [center.x / 1e6, center.y / 1e6] == pytest.approx(corner["center_mm"], abs=0.000004)
        assert arc.GetRadius() / 1e6 == pytest.approx(lane["radius_mm"], abs=0.000004)
        for line, node in [(line_in, arc.GetStart()), (line_out, arc.GetEnd())]:
            direction = line.GetEnd() - line.GetStart()
            radial = node - center
            assert (
                abs(np.dot([direction.x, direction.y], [radial.x, radial.y]))
                <= 5 * direction.EuclideanNorm()
            )


def test_corner_rejects_insufficient_runout_and_unprintable_inner_edge():
    from cec_toolkit.curves import make_corner

    base = dict(
        name="corner",
        points_mm=[[0, 0], [1, 0], [1, 3]],
        nets=["P", "N"],
        layer="F.Cu",
        width_mm=0.12,
        pitch_mm=0.25,
    )
    with pytest.raises(ValueError, match="too short"):
        make_corner(dict(base, radius_mm=2))
    with pytest.raises(ValueError, match="Inside radius"):
        make_corner(dict(base, radius_mm=0.17))
    with pytest.raises(ValueError, match="reversal"):
        make_corner(dict(base, points_mm=[[0, 0], [1, 0], [0, 0]], radius_mm=0.5))
