"""Native proofs for local fillets and nonlocal contacts on timing runs."""

from itertools import pairwise

import pcbnew as k
import pytest

import cec_route_fillets as fillets
import cec_route_shortcuts as cuts
import cec_swig_guard
from cec_route_quality import analyze_board
from cec_campaign import craft as campaign
from cec_pipeline import craft as pipeline

cec_swig_guard.pin()


@pytest.fixture
def board():
    b = k.BOARD()
    b.Add(k.NETINFO_ITEM(b, "renamed"))
    return b


def metal(b, *points, width=103000, layer=k.F_Cu):
    t = k.PCB_TRACK(b) if len(points) == 2 else k.PCB_ARC(b)
    t.SetLayer(layer)
    t.SetNet(b.FindNet("renamed"))
    t.SetWidth(width)
    t.SetStart(k.VECTOR2I(*points[0]))
    if len(points) == 3:
        t.SetMid(k.VECTOR2I(*points[1]))
    t.SetEnd(k.VECTOR2I(*points[-1]))
    b.Add(t)
    return t


def bend(b, reverse=False):
    # Translated AUX_RX2_P double fillet. The two tested caps are on the
    # first and third strokes, separated by a 93.317 um arc. The middle
    # straight is only 10.798 um long. Include both following neighbors.
    strokes = [
        ((0, 0), (0, -334725)),
        ((30888, 86096), (7956, 45735), (0, 0)),
        ((37752, 94431), (30888, 86096)),
        ((70287, 180499), (61130, 134777), (37752, 94431)),
        ((237193, 5104229), (70287, 180499)),
    ]
    return [metal(b, *(points[::-1] if reverse else points)) for points in strokes]


def audit(b, **options):
    return analyze_board(b, critical_nets={"renamed"}, allow_curved_nets={"renamed"}, **options)


@pytest.mark.parametrize("reverse", [False, True])
def test_tangent_chain_has_no_exposed_cap_notch(board, reverse):
    parts = bend(board, reverse)
    original = analyze_board(board, critical_nets={"renamed"})
    assert original["blocking_count"] and not original["fillet_contacts"]
    report = audit(board)
    scoped = audit(board, track_uuid_scope={cuts.uid(parts[0])})
    assert report["fillet_contact_count"] == 2
    (row,) = scoped["fillet_contacts"]
    assert row in report["fillet_contacts"]
    assert row["opening_angle_deg"] == pytest.approx(39.472, abs=0.002)
    assert row["severity"] == "review" and not row["retirement_or_shortcut_authorized"]
    proof = row["fillet"]
    # KiCad rounds the center again after translation or reversal.
    assert proof["arc_length_mm"] == parts[1].GetLength() / 1e6
    assert proof["arc_length_mm"] == pytest.approx(0.093317, abs=0.00005)
    assert proof["max_tangent_jump_deg"] < 0.1 and proof["upper_overlap_mm2"] > 0
    assert proof["all_nonadjacent_overlaps_contained"]
    assert proof["ordered_track_uuids"] == [cuts.uid(t) for t in parts]
    assert report["blocking_count"] == 0 and not report["craft_ok"]  # raw heading is independent


@pytest.mark.parametrize(
    "case", ["branch", "crossing", "via", "pad", "zone", "width", "kink", "uncertain"]
)
def test_no_fillet_when_there_is_another_access_or_inadequate_proof(board, case, monkeypatch):
    parts = bend(board)
    if case == "branch":
        metal(board, (30888, 86096), (400000, 86096))
    if case == "crossing":
        metal(board, (-400000, 46000), (400000, 46000))
    if case == "via":
        v = k.PCB_VIA(board)
        v.SetPosition(k.VECTOR2I(40000, 54000))
        v.SetLayerPair(k.F_Cu, k.B_Cu)
        v.SetWidth(300000)
        v.SetDrill(150000)
        v.SetNet(board.FindNet("renamed"))
        board.Add(v)
    if case == "pad":
        fp = k.FOOTPRINT(board)
        board.Add(fp)
        pad = k.PAD(fp)
        pad.SetAttribute(k.PAD_ATTRIB_SMD)
        pad.SetLayerSet(k.LSET.FrontMask())
        pad.SetPosition(k.VECTOR2I(8000, 45000))
        pad.SetSize(k.VECTOR2I(10000, 10000))
        pad.SetNet(board.FindNet("renamed"))
        fp.Add(pad)
    if case == "zone":
        zone = k.ZONE(board)
        zone.SetNet(board.FindNet("renamed"))
        zone.SetLayer(k.F_Cu)
        zone.Outline().NewOutline()
        for x, y in [(0, 0), (100000, 0), (100000, 100000), (0, 100000)]:
            zone.Outline().Append(k.VECTOR2I(x, y))
        board.Add(zone)
    if case == "width":
        parts[1].SetWidth(102999)
    if case == "kink":
        parts[1].SetMid(k.VECTOR2I(14500, 46000))
    if case == "uncertain":

        def fail(*args, **kwargs):
            raise ValueError("unresolved_native_arc")

        monkeypatch.setattr(fillets, "arc_bounds", fail)
    report = audit(board, track_uuid_scope={cuts.uid(parts[0])})
    assert not report["fillet_contacts"]
    assert any(
        x["type"] == "offset_acute_contact" and x["severity"] == "blocking"
        for x in report["issues"]
    )


def test_acute_vtt_branch_is_still_blocking(board):
    metal(board, (-103950, 67650), (0, 0), width=153000)
    metal(board, (-418651, 192256), (0, 0), width=156000)
    metal(board, (0, 0), (1000000, 0), width=153000)
    (branch,) = [x for x in audit(board)["issues"] if x["type"] == "acute_branch_junction"]
    assert branch["opening_angle_deg"] == pytest.approx(8.39, abs=0.001)
    assert branch["severity"] == "blocking" and branch["junction_degree"] == 3


def crossing(b, offset=0):
    # A single open centerline. The first and fourth strokes cross at
    # right angles (0.0256 mm²) across 11.134 mm of intended route.
    points = [
        (0, 0),
        (4000000, 0),
        (4000000, 2567000),
        (1000000, 2567000),
        (1000000, -2000000),
        (8000000, -2000000),
        (8000000, 0),
    ]
    items = [metal(b, a, z, width=160000) for a, z in pairwise(points)]
    items[2].SetStart(k.VECTOR2I(4000000 - offset, 2567000))
    return items


@pytest.mark.parametrize("offset", [0, 9])
def test_remote_crossing_blocks_with_or_without_quantized_tip(board, offset):
    parts = crossing(board, offset)
    report = audit(board)
    (cut,) = [x for x in report["issues"] if x["type"] == "copper_shortcut"]
    assert not report["ok"] and not report["craft_ok"] and cut["severity"] == "blocking"
    assert cut["nominal_bypass_mm"] == pytest.approx(11.134, abs=1e-5)
    assert cut["lower_overlap_mm2"] == pytest.approx(0.0256, abs=0.000002)
    assert not cut["delay_qualified"] and cut["nearest_gap_mm"] == 0
    assert cut["track_uuids"] == sorted([cuts.uid(parts[0]), cuts.uid(parts[3])])
    assert audit(board, track_uuid_scope={cuts.uid(parts[3])})["copper_shortcut_count"] == 1
    assert not audit(board, track_uuid_scope={cuts.uid(parts[-1])})["copper_shortcut_count"]
    for consumer in (campaign, pipeline):
        before = consumer.inventory(report)
        cut["nominal_bypass_mm"] += 1
        assert not consumer.compare(before, consumer.inventory(report))["ok"]


def test_shallow_overlap_and_two_detours_survive(board):
    # Two U-shaped detours with parallel legs. Their closest points are
    # not unique. The pair nearest the bend alone would hide each bypass.
    points = [
        (0, 0),
        (0, 1000000),
        (155000, 1000000),
        (155000, 0),
        (2000000, 0),
        (2000000, 1000000),
        (2155000, 1000000),
        (2155000, 0),
    ]
    strokes = [metal(board, a, b, width=160000) for a, b in pairwise(points)]
    found = cuts.shortcuts(board.GetTracks())
    pairs = {
        tuple(x["track_uuids"])
        for x in found
        if x["lower_overlap_mm2"] and x["nominal_bypass_mm"] >= 1.999
    }
    for i in (0, 4):
        assert tuple(sorted(map(cuts.uid, (strokes[i], strokes[i + 2])))) in pairs


def test_uncertain_contact_is_not_clean(board, monkeypatch):
    crossing(board)

    def refuse(*args):
        raise cuts.Unknown("invalid_native_polygon")

    monkeypatch.setattr(cuts, "_shape", refuse)
    report = audit(board)
    (issue,) = [x for x in report["issues"] if x["type"] == "copper_shortcut_unverified"]
    assert issue["lower_overlap_mm2"] is None and not report["ok"]


def test_contact_inside_a_remote_run_is_not_excused_by_a_local_fillet(board):
    bend(board)
    points = [
        (x + 5000000, y + 5000000)
        for x, y in [
            (0, 0),
            (0, 4000000),
            (2000000, 4000000),
            (2000000, 1000000),
            (-1000000, 1000000),
        ]
    ]
    for p, q in pairwise(points):
        metal(board, p, q)
    report = audit(board)
    assert report["copper_shortcut_count"] and not report["fillet_contacts"]
    assert any(x["type"] == "offset_acute_contact" for x in report["issues"])


@pytest.mark.parametrize("reverse", [True, False])
def test_retrace_projection_and_offset_caps_have_distinct_geometry(board, reverse):
    # U11 ground, VTT split and C173 service joint, all on a renamed net.
    for start, end, width in [
        ((104241254, 70740641), (103570254, 70740641), 160000),
        ((103841254, 70740641), (104241254, 70740641), 190000),
        ((101520000, 71786516), (101520000, 73500000), 150000),
        ((101520000, 73500000), (101475186, 72498765), 210000),
        ((109502973, 73449981), (109500400, 73926001), 240000),
        ((109667715, 73440398), (109950000, 75750000), 240000),
    ]:
        ends = (end, start) if reverse else (start, end)
        metal(board, *ends, width=width, layer=k.B_Cu)
    issues = [r for r in audit(board)["issues"] if "contact_geometry" in r]
    assert len(issues) == 3
    assert all(r["retirement_or_shortcut_authorized"] is False for r in issues)
    split, ground, tip = [r["contact_geometry"] for r in sorted(issues, key=lambda r: r["at_mm"])]
    assert ground["collinear_retrace_mm"] == ground["projected_run_mm"] == 0.4
    assert split["centerlines_meet"] and split["collinear_retrace_mm"] == 0
    assert split["projected_run_mm"] == 1.001235
    assert not tip["centerlines_meet"] and tip["collinear_retrace_mm"] == 0
    assert tip["axis_gap_mm"] > 0
    assert tip["cap_overlap_mm"] == pytest.approx(0.24 - (0.164742**2 + 0.009583**2) ** 0.5)


def test_ordinary_three_arm_departure_does_not_retrace(board):
    for end in [(0, -510000), (0, 800000), (500000, 0)]:
        metal(board, (0, 0), end, width=180000)
    assert not [r for r in audit(board)["issues"] if "contact_geometry" in r]
