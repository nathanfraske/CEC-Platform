"""Public native regression for finite-width launches and downstream branch contacts."""

import hashlib
import json
from pathlib import Path

import pytest

from cec_toolkit.runtime import invoke


@pytest.fixture
def routed(tmp_path):
    k = pytest.importorskip("pcbnew")
    b = k.BOARD()
    b.SetCopperLayerCount(4)
    nets = {}

    def net(name):
        if name not in nets:
            nets[name] = k.NETINFO_ITEM(b, name)
            b.Add(nets[name])
        return nets[name]

    def xy(pos):
        return k.VECTOR2I(*(k.FromMM(n) for n in pos))

    def trace(name, a, z, width=0.2, mid=None, foil=k.F_Cu):
        item = k.PCB_ARC(b) if mid is not None else k.PCB_TRACK(b)
        item.SetStart(xy(a))
        if mid is not None:
            item.SetMid(xy(mid))
        item.SetEnd(xy(z))
        item.SetWidth(k.FromMM(width))
        item.SetLayer(foil)
        item.SetNet(net(name))
        b.Add(item)

    # An unsplit tee. The curved branch crosses one ray of its continuous trunk twice.
    trace("CROSS", (-2, 0), (6, 0))
    trace("CROSS", (0, 0), (1, 1))
    trace("CROSS", (1, 1), (3, 1), mid=(2, -0.5))

    # Collinear arms change width independently. A wider terminal section meets
    # the other arm after an interval of air, with no centerline intersection.
    trace("WIDE", (-1, 10), (0, 10))
    trace("WIDE", (0, 10), (8, 10), width=0.1)
    trace("WIDE", (0, 10), (1, 10.45), width=0.1)
    trace("WIDE", (1, 10.45), (4, 10.45), width=0.1)
    trace("WIDE", (4, 10.45), (8, 10.45), width=0.9)

    # Two native forks bound a diamond. The arms meet at a registered endpoint.
    for a, z in [
        ((-1, 20), (0, 20)),
        ((0, 20), (2, 21)),
        ((2, 21), (4, 20)),
        ((0, 20), (2, 19)),
        ((2, 19), (4, 20)),
        ((4, 20), (5, 20)),
    ]:
        trace("DIAMOND", a, z)
    via = k.PCB_VIA(b)
    via.SetPosition(xy((4, 20)))
    via.SetLayerPair(k.F_Cu, k.B_Cu)
    via.SetWidth(k.FromMM(0.6))
    via.SetDrill(k.FromMM(0.3))
    via.SetNet(net("DIAMOND"))
    b.Add(via)

    # These projections intersect the horizontal arm on another foil and net.
    trace("PLAIN", (0, 30), (5, 30))
    trace("PLAIN", (3, 28), (3, 32), foil=k.In1_Cu)
    trace("OTHER", (4, 28), (4, 32))

    # Two rays depart from different positions inside a large real native land.
    # Their centerlines cross in the land and the shared copper stops inside it.
    fp = k.FOOTPRINT(b)
    fp.SetReference("U1")
    b.Add(fp)
    pad = k.PAD(fp)
    pad.SetNumber("1")
    pad.SetAttribute(k.PAD_ATTRIB_SMD)
    pad.SetLayerSet(k.LSET.FrontMask())
    pad.SetShape(k.PAD_SHAPE_RECT)
    pad.SetSize(xy((6, 3)))
    pad.SetPosition(xy((50, 30)))
    pad.SetNet(net("LAND"))
    fp.Add(pad)
    trace("LAND", (50, 30.06), (55, 29.6))
    trace("LAND", (50, 29.94), (55, 30.4))
    # A single arc leaves and returns to the same land. Traversing it in reverse
    # does not create a second physical wire.
    other_pad = k.PAD(fp)
    other_pad.SetNumber("2")
    other_pad.SetAttribute(k.PAD_ATTRIB_SMD)
    other_pad.SetLayerSet(k.LSET.FrontMask())
    other_pad.SetShape(k.PAD_SHAPE_RECT)
    other_pad.SetSize(xy((2, 0.4)))
    other_pad.SetPosition(xy((50.5, 40)))
    other_pad.SetNet(net("LAND_RETURN"))
    fp.Add(other_pad)
    trace("LAND_RETURN", (50, 40), (51, 40), mid=(50.5, 40.65))

    path = tmp_path / "forks.kicad_pcb"
    k.SaveBoard(str(path), b)
    return path


def reports(path, workspace, **options):
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    reply = invoke("route_bends", dict(board=str(path), **options), workspace)
    assert reply["ok"], reply
    assert reply["board_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest() == before
    return reply, Path(reply["directory"])


def test_native_forks(routed, tmp_path):
    result, folder = reports(routed, tmp_path, fork_overlap=True)
    detail = json.loads((folder / "fork-overlap.json").read_text())
    assert result["fork_overlap"]["groups"] == 6
    assert detail["board_sha256"] == result["board_sha256"]
    indexed = {row["net"]: row for row in detail["groups"]}
    assert {"CROSS", "WIDE", "DIAMOND", "LAND", "LAND_RETURN"} == set(indexed)

    crossed = next(p for p in indexed["CROSS"]["pairs"] if p["flags"])
    assert len(crossed["downstream_centerline_crossings_mm"]) == 2
    assert crossed["separate_copper_patches"] == 2
    assert crossed["shared_copper_patches"] == 3
    assert all(
        1 < x < 3 and abs(y) < 1e-6 for x, y in crossed["downstream_centerline_crossings_mm"]
    )

    expanded = next(p for p in indexed["WIDE"]["pairs"] if p["flags"])
    assert expanded["flags"] == ["separated_copper_contact"]
    assert all(len(side) == 2 for side in expanded["contact_intervals_mm"])
    assert any(arm["widths_mm"] == [0.1, 0.9] for arm in indexed["WIDE"]["arms"])

    for diamond in [row for row in detail["groups"] if row["net"] == "DIAMOND"]:
        joined = next(p for p in diamond["pairs"] if p["flags"])
        assert len(joined["downstream_centerline_crossings_mm"]) == 1
        assert joined["downstream_centerline_crossings_mm"][0][0] in (0, 4)
        assert joined["separate_copper_patches"] == 1
        at_rejoin = joined["native_copper_context"]["centerline_crossings"][0]
        if joined["downstream_centerline_crossings_mm"][0][0] == 4:
            assert at_rejoin["entirely_covered"]
            assert {item["kind"] for item in at_rejoin["intersections"]} == {"drill", "land"}
        else:
            assert not at_rejoin["entirely_covered"]

    land = indexed["LAND"]
    assert land["kind"] == "pad" and land["contact"] == "U1.1" and not land["review"]
    pair = land["pairs"][0]
    assert all(exit_mm > 3 for exit_mm in pair["root_land_exit_mm"])
    assert pair["shared_copper_area_mm2"] > 0 and not pair["downstream_centerline_crossings_mm"]
    same = indexed["LAND_RETURN"]["pairs"][0]
    assert same["topology"] == "returns_to_same_land" and same["path_outside_land_mm"] > 0
    assert not same["flags"]

    # A different review filter changes the flag without removing measurements.
    _, alternate = reports(
        routed, tmp_path, net_regex="^WIDE$", fork_overlap=True, root_overlap_mm=0
    )
    reviewed = json.loads((alternate / "fork-overlap.json").read_text())["groups"][0]["pairs"]
    wider = next(p for p in reviewed if p["separate_copper_patches"])
    assert "long_common_launch" in wider["flags"]
    assert wider["contact_intervals_mm"] == expanded["contact_intervals_mm"]


def test_default_and_unbranched(routed, tmp_path):
    ordinary, folder = reports(routed, tmp_path, net_regex="^PLAIN$")
    assert "fork_overlap" not in ordinary and not (folder / "fork-overlap.json").exists()
    selected, _ = reports(routed, tmp_path, fork_overlap=True, net_regex="^PLAIN$")
    assert selected["fork_overlap"]["groups"] == selected["fork_overlap"]["pairs"] == 0
