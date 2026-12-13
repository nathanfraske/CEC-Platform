import importlib.util
from pathlib import Path
import sys

import pytest


SCRIPTS = str(Path(__file__).resolve().parents[1] / "scripts")
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)


def test_explicit_profile_and_bevelled_alternatives():
    pytest.importorskip("shapely")
    from cec_manhattan_audit import _alternatives, _profile

    with pytest.raises(ValueError, match="explicit"):
        _profile({})
    with pytest.raises(ValueError, match="Default"):
        _profile({"net_classes": ["Default"]})
    for points in _alternatives((0, 0), (6_000_000, 1_000_000), 300_000, 250_000):
        assert points[0] == (0, 0)
        assert points[-1] == (6_000_000, 1_000_000)
        assert points[1] == (295918, 49320)
        assert points[-2] == (5704082, 950680)
        dx = abs(points[3][0] - points[2][0])
        dy = abs(points[3][1] - points[2][1])
        assert dx == dy == 250_000


@pytest.mark.skipif(importlib.util.find_spec("pcbnew") is None, reason="KiCad bindings unavailable")
def test_native_span_selection_clearance_and_read_only(tmp_path):
    pytest.importorskip("shapely")
    import pcbnew as k

    from cec_manhattan_audit import _sha, audit

    board = k.BOARD()
    edge = k.PCB_SHAPE()
    edge.SetShape(k.SHAPE_T_RECT)
    edge.SetStart(k.VECTOR2I(0, 0))
    edge.SetEnd(k.VECTOR2I(40_000_000, 40_000_000))
    edge.SetLayer(k.Edge_Cuts)
    board.Add(edge)
    nets = {}
    for name in (
        "RESET_N", "PRESENT", "LED_GPIO", "BRANCH", "DDR_FAKE", "GPIO_P", "GPIO_N", "OBSTACLE",
    ):
        net = k.NETINFO_ITEM(board, name)
        board.Add(net)
        nets[name] = net

    def copper(net, a, b):
        track = k.PCB_TRACK(board)
        track.SetStart(k.VECTOR2I(*a))
        track.SetEnd(k.VECTOR2I(*b))
        track.SetLayer(k.F_Cu)
        track.SetWidth(150_000)
        track.SetNet(nets[net])
        board.Add(track)

    copper("RESET_N", (5_000_000, 6_000_000), (8_000_000, 6_500_000))
    copper("RESET_N", (8_000_000, 6_500_000), (11_000_000, 7_000_000))
    copper("PRESENT", (5_000_000, 10_000_000), (11_000_000, 11_000_000))
    copper("LED_GPIO", (5_000_000, 14_000_000), (5_450_000, 14_450_000))
    copper("BRANCH", (5_000_000, 16_000_000), (11_000_000, 17_000_000))
    copper("BRANCH", (8_000_000, 16_500_000), (8_000_000, 17_300_000))
    copper("DDR_FAKE", (5_000_000, 18_000_000), (11_000_000, 19_000_000))
    copper("GPIO_P", (5_000_000, 22_000_000), (11_000_000, 23_000_000))
    copper("GPIO_N", (5_000_000, 24_000_000), (11_000_000, 25_000_000))
    # One obstructed L orientation. The other remains locally clear.
    copper("OBSTACLE", (9_000_000, 9_600_000), (9_000_000, 10_150_000))
    path = tmp_path / "board.kicad_pcb"
    assert k.SaveBoard(str(path), board)
    before = _sha(path)
    report = audit(path, {"net_patterns": ["RESET_N|PRESENT|LED_GPIO|BRANCH|DDR_FAKE|GPIO_[PN]"]})
    assert report["board_sha256"] == _sha(path) == before
    assert report["mutates_board"] is False
    assert report["excluded_nets"] == {
        "DDR_FAKE": ["protected_net_name"],
        "GPIO_N": ["differential_pair_partner"],
        "GPIO_P": ["differential_pair_partner"],
    }
    findings = {row["net"]: row for row in report["findings"]}
    assert set(findings) == {"RESET_N", "PRESENT", "BRANCH"}
    assert len(findings["RESET_N"]["track_uuids"]) == 2
    assert findings["RESET_N"]["status"] == "geometry_candidate"
    assert any(path.get("reason") == "copper_clearance" for path in findings["PRESENT"]["alternatives"])
    assert findings["PRESENT"]["status"] == "geometry_candidate"
    assert {path.get("reason") for path in findings["BRANCH"]["alternatives"]} == {
        "same_net_contact_in_changed_section"
    }
