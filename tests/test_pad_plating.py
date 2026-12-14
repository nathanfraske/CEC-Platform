"""Native plated land, slot and stencil regressions for both faces."""

import json
from pathlib import Path

import pytest
import shapely as sh

from cec_toolkit import pad_plating as plating
from cec_toolkit.paths import sha
from cec_toolkit.plating_geometry import Region, interception, measure

from test_assembly_layers import land, line, part, save

k = pytest.importorskip("pcbnew")


@pytest.fixture
def board():
    b = k.BOARD()
    for net in ("COMMON", "OTHER"):
        b.Add(k.NETINFO_ITEM(b, net))
    return b


def via(b, x=10, *, net="COMMON", finished=True):
    v = k.PCB_VIA(b)
    v.SetViaType(k.VIATYPE_THROUGH)
    v.SetLayerPair(k.F_Cu, k.B_Cu)
    # A free via retains its assigned net when KiCad saves the shorted fixture.
    v.SetIsFree(True)
    v.SetNet(b.FindNet(net))
    v.SetPosition(k.VECTOR2I_MM(x, 10))
    v.SetDrill(k.FromMM(0.5))
    v.SetWidth(k.FromMM(0.8))
    v.SetFrontTentingMode(k.TENTING_MODE_TENTED)
    v.SetBackTentingMode(k.TENTING_MODE_NOT_TENTED)
    v.SetCappingMode(k.CAPPING_MODE_CAPPED if finished else k.CAPPING_MODE_NOT_CAPPED)
    v.SetFillingMode(k.FILLING_MODE_FILLED if finished else k.FILLING_MODE_NOT_FILLED)
    b.Add(v)
    return v


def slot(b, y):
    fp = part(b, "TB2")
    p = k.PAD(fp)
    fp.Add(p)
    p.SetNumber("1")
    p.SetNet(b.FindNet("COMMON"))
    p.SetPosition(k.VECTOR2I_MM(10, y))
    p.SetAttribute(k.PAD_ATTRIB_PTH)
    p.SetShape(k.PAD_SHAPE_OVAL)
    p.SetSize(k.VECTOR2I_MM(3, 2))
    p.SetDrillShape(k.PAD_DRILL_SHAPE_OBLONG)
    p.SetDrillSize(k.VECTOR2I_MM(2, 1.2))
    p.SetOrientationDegrees(90)
    layers = k.LSET()
    for layer in (k.F_Cu, k.B_Cu, k.B_Mask):
        layers.AddLayer(layer)
    p.SetLayerSet(layers)
    return p


def observe(b, tmp_path, **kwargs):
    report = plating.audit(save(b, tmp_path), **kwargs)
    assert report["complete"], report["unresolved"]
    return report["observations"]


@pytest.mark.parametrize(
    "x,placement,gap,hold",
    [
        (9.14, "near", 0.11, True),
        (9.25, "touch", 0, True),
        (9.45, "crosses_edge", -0.2, True),
        (9.6, "crosses_edge", -0.35, True),
        (9.75, "contained", -0.5, True),
        (10, "contained", -0.75, False),
    ],
)
def test_via_interception_uses_radius_and_signed_enclosure(
    board, tmp_path, x, placement, gap, hold
):
    pad = land(board, part(board, "RS2"), 10, paste=True)
    hole = via(board, x)
    (row,) = observe(board, tmp_path)
    assert row["drill"]["uuid"] == hole.m_Uuid.AsString()
    assert row["land"]["uuid"] == pad.m_Uuid.AsString()
    assert row["layer"] == "F.Cu" and row["same_net"] and row["filled_and_capped"]
    assert row["bore"]["placement"] == placement
    assert row["bore"]["gap_mm"] == pytest.approx(gap)
    assert row["bore"]["containment_mm"] == pytest.approx(x - 9.75)
    assert row["bore"]["center_inset_mm"] == pytest.approx(x - 9.5)
    assert row["mask_web"] is None and row["paste_to_bore"]["gap_mm"] == pytest.approx(gap)
    assert row["review_required"] is hold and row["severity"] == "advisory"


@pytest.mark.parametrize("net,finish", [("COMMON", False), ("OTHER", True)])
def test_containment_alone_does_not_clear_a_via(board, tmp_path, net, finish):
    f = part(board, "U1")
    land(board, f, 10, back=True)
    window = line(f, k.B_Paste)
    via(board, net=net, finished=finish)
    report = plating.audit(save(board, tmp_path))
    (row,) = report["observations"]
    assert row["type"] == "via_in_pad" and row["review_required"]
    assert row["same_net"] is (net == "COMMON") and row["filled_and_capped"] is finish
    assert row["mask_web"]["relation"] == "overlap"
    assert row["paste_to_bore"]["source"]["uuid"] == window.m_Uuid.AsString()
    assert report["summary"]["via_contacts_by_land_paste"] == {"local_paste": {"contained": 1}}


def test_rotated_component_slot_copper_custom_mask_and_paste_are_distinct(board, tmp_path):
    pad = land(board, part(board, "RS2"), 10, "2", paste=True)
    pad.SetLocalSolderPasteMargin(k.FromMM(-0.05))
    component = slot(board, 7.9)
    mask = line(board, k.F_Mask)
    mask.SetStart(k.VECTOR2I_MM(10, 7))
    mask.SetEnd(k.VECTOR2I_MM(10, 8.2))
    mask.SetWidth(k.FromMM(2))
    (row,) = observe(board, tmp_path)
    assert row["type"] == "smd_pth_near" and row["same_net"]
    assert row["drill"]["uuid"] == component.m_Uuid.AsString()
    assert row["mask_web"]["target"]["uuid"] == mask.m_Uuid.AsString()
    for field, value in {
        "outer_land": 0.1,
        "bore": 0.6,
        "paste_to_outer": 0.15,
        "paste_to_bore": 0.65,
        "mask_to_bore": 0.6,
        "mask_web": 0.3,
    }.items():
        assert row[field]["gap_mm"] == pytest.approx(value, abs=0.00025)
    assert not observe(board, tmp_path, review_mm=0.05)
    mask.SetLayer(k.B_Mask)
    (other,) = observe(board, tmp_path)
    assert other["mask_web"] is None


@pytest.mark.parametrize(
    "y,outer,bore",
    [
        (8, "touch", "clear"),
        (8.1, "overlap", "clear"),
        (8.5, "overlap", "touch"),
        (8.6, "overlap", "overlap"),
    ],
)
def test_component_bore_and_outer_contact_are_independent(board, tmp_path, y, outer, bore):
    land(board, part(board, "J3"), 10)
    slot(board, y)
    (row,) = observe(board, tmp_path, review_mm=0)
    assert row["drill"]["drill_kind"] == "pth"
    assert row["bore"]["relation"] == bore and row["outer_land"]["relation"] == outer
    assert row["review_required"] and row["severity"] == "advisory"


@pytest.mark.parametrize(
    "gap,rule", [(0.02065, "via_land_near"), (0, "via_land_touch"), (-0.001, "via_land_overlap")]
)
def test_outer_annulus_sliver_is_reviewed_when_bore_misses_pad(board, tmp_path, gap, rule):
    land(board, part(board, "U14"), 10, "11", back=True)
    v = via(board)
    v.SetBackTentingMode(k.TENTING_MODE_TENTED)
    v.SetPosition(k.VECTOR2I(round((9.1 - gap) * 1e6), 10_000_000))
    (row,) = observe(board, tmp_path)
    assert row["type"] == rule and row["review_required"]
    assert row["bore"]["gap_mm"] == pytest.approx(gap + 0.15)
    assert row["outer_land"]["gap_mm"] == pytest.approx(gap)
    assert row["zone_support"] != "saved_fill_across_witness"


def test_curved_corner_and_a_void_cannot_get_rectangular_credit(board, tmp_path):
    pad = land(board, part(board, "U1"), 10)
    pad.SetShape(k.PAD_SHAPE_ROUNDRECT)
    pad.SetRoundRectRadiusRatio(0.4)
    v = via(board)
    v.SetPosition(k.VECTOR2I_MM(9.48, 9.48))
    (row,) = observe(board, tmp_path)
    assert row["bore"]["placement"] == "crosses_edge"
    assert row["bore"]["gap_mm"] == pytest.approx((2 * 0.42**2) ** 0.5 - 0.65)
    # A slot axis passing through a custom land's internal cutout.
    land_shape = Region(sh.box(0, 0, 4, 4).difference(sh.box(1, 1, 3, 3)), error=0.00025)
    assert measure(land_shape, Region(sh.Point(2, 2), 0.2), 0.2)["gap_mm"] == 0.8
    hole = Region(sh.LineString([(0.5, 2), (3.5, 2)]), 0.2)
    assert interception(land_shape, hole, 0)["placement"] == "crosses_edge"
    assert interception(land_shape, Region(sh.Point(-0.2, 2), 0.2), 0.2)["placement"] == "uncertain"


@pytest.mark.parametrize("hole", [True, False])
def test_same_net_saved_fill_requires_a_complete_local_witness(board, tmp_path, hole):
    land(board, part(board, "U14"), 10)
    # A 20.65 um nominal interval like U14.11, with or without a void.
    v = via(board)
    v.SetPosition(k.VECTOR2I(9_079_350, 10_000_000))
    (first,) = observe(board, tmp_path)
    assert first["review_required"] and first["outer_land"]["gap_mm"] == 0.02065
    z = k.ZONE(board)
    z.SetNet(board.FindNet("COMMON"))
    z.SetLayer(k.F_Cu)
    shape = k.SHAPE_POLY_SET()
    for target in (z.Outline(), shape):
        target.NewOutline()
        for x, y in [(8, 8), (12, 8), (12, 12), (8, 12)]:
            target.Append(k.VECTOR2I_MM(x, y))
    if hole:
        shape.NewHole()
        for x, y in [(9.48, 9.9), (9.48, 10.1), (9.49, 10.1), (9.49, 9.9)]:
            shape.Append(k.VECTOR2I_MM(x, y), 0, 0)
        shape.Fracture()
    z.SetFilledPolysList(k.F_Cu, shape)
    z.SetIsFilled(True)
    board.Add(z)
    z.SetNeedRefill(False)
    (row,) = observe(board, tmp_path)
    assert row["review_required"] is hole
    assert ("fill_witness" in row["outer_land"]) is not hole
    z.SetNeedRefill(True)
    issues = []
    backing = plating._local_fill(board, k, k.F_Cu, issues)
    assert backing("COMMON", first["outer_land"]) == "unknown"
    assert issues[0]["reason"] == "missing_or_stale_fill"


@pytest.mark.parametrize("value", [-0.1, True, float("inf"), float("nan"), "0"])
def test_margin_validation_precedes_native_read(value):
    with pytest.raises(ValueError, match="pad_plating_review_mm"):
        plating.audit("unused", review_mm=value)


@pytest.mark.parametrize("limit", [None, 0])
def test_fab_and_receiving_repair_queue_keep_advisory_and_incomplete_separate(
    board, tmp_path, monkeypatch, limit
):
    from cec_route_quality import analyze_board
    from cec_toolkit.runtime import invoke
    from cec_toolkit.review import review, profile_for
    from cec_toolkit.fabrication import margins

    land(board, part(board, "RS2"), 10, paste=True)
    edge = via(board, 9.45)
    land(board, part(board, "U2"), 15, back=True, paste=True)
    via(board, 15)
    line(part(board, "J3"), k.F_Paste)
    path = save(board, tmp_path)
    identity = sha(path)
    args = dict(board=str(path), pad_plating_review_mm=0.15)
    if limit is None:
        result = invoke("fab_margins", args, tmp_path)
        assert result["ok"], result
    else:
        monkeypatch.setattr(plating, "MAX_PAIRS", limit)
        result = margins(tmp_path, args, tmp_path)
        assert "pad_plating" in result["incomplete_checks"]
    report = json.loads(Path(result["checks"]["pad_plating"]["report"]).read_text())
    assert report["review_mm"] == 0.15 and report["complete"] is (limit is None)
    assert not report["release_authority"]
    (tmp_path / "pcb-review-profile.json").write_text(
        json.dumps(dict(format="cec.pcb-review.v1", pad_plating_review_mm=0.15))
    )
    profile = profile_for(tmp_path, {}, path)
    craft = analyze_board(k.LoadBoard(str(path)))
    craft["board_sha256"] = identity
    received = dict(
        board=str(path),
        checked_board_sha256=identity,
        state="native_checks_passed",
        outstanding_checks=[],
    )
    review(
        tmp_path,
        received,
        tmp_path,
        profile,
        None,
        craft,
        dict(board_sha256=identity, complete=True),
    )
    assert json.loads(Path(received["pad_plating"]["report"]).read_text()) == report
    assert received["review_scope"]["pad_plating"] == (
        "assessed" if limit is None else "incomplete"
    )
    queue = json.loads((tmp_path / "repair-queue.json").read_text())
    rules = {r["rule"] for r in queue["rows"]}
    assert "cross_part_paste_overlap" in rules and "via_in_pad" not in rules
    if limit is None:
        (entry,) = [r for r in queue["rows"] if r["rule"] == "via_bore_crosses_land"]
        assert edge.m_Uuid.AsString() in entry["native_ids"]
        assert entry["priority"] > 1 and entry["evidence"]["filled_and_capped"]
        assert received["pad_plating"]["summary"]["inventory_only"] == 1
        assert not any(r["group"] == "pad_plating" for r in queue["inventory"])
        from cec_toolkit.repair_plan import group_actions

        other = dict(entry, id="other", net="ANOTHER")
        reverse = dict(entry, id="back", layer="B.Cu")
        bare = dict(
            entry, id="unfinished", evidence=dict(entry["evidence"], filled_and_capped=False)
        )
        actions = list(group_actions([entry, other, reverse, bare]))
        assert [r["witness_count"] for r in actions] == [2, 1, 1]
        assert actions[0]["target_ids"] == [entry["id"], "other"]
    else:
        assert "pad_plating_incomplete" in rules
    assert sha(path) == identity


def test_bulk_receive_sees_edge_and_recheck_accepts_full_enclosure(board, tmp_path):
    """Exercise the real receive and private trial entry points on generated input."""
    from cec_toolkit.runtime import invoke

    project = tmp_path / "fixture"
    project.mkdir()
    edge = k.PCB_SHAPE(board)
    edge.SetShape(k.SHAPE_T_RECTANGLE)
    edge.SetStart(k.VECTOR2I_MM(0, 0))
    edge.SetEnd(k.VECTOR2I_MM(20, 20))
    edge.SetLayer(k.Edge_Cuts)
    board.Add(edge)
    land(board, part(board, "U4"), 10, paste=True)
    v = via(board, 9.45)
    path = save(board, project)
    original = sha(path)
    (project / "pcb-review-profile.json").write_text(
        json.dumps(dict(format="cec.pcb-review.v1", pad_plating_review_mm=0.12))
    )

    def run(name, **args):
        result = invoke(name, args, tmp_path)
        assert result["ok"], result
        return result

    start = run("bulk_begin", board=str(path), intent="Inspect edge capture")
    result = run("bulk_receive", session=start["session"], revision=start["revision"])
    report = json.loads(Path(result["pad_plating"]["report"]).read_text())
    assert report["board_sha256"] == result["checked_board_sha256"]
    assert report["review_mm"] == 0.12 and report["complete"]
    queue = json.loads(Path(result["repair_queue"]["report"]).read_text())
    (finding,) = [r for r in queue["rows"] if r["rule"] == "via_bore_crosses_land"]
    assert v.m_Uuid.AsString() in finding["native_ids"]
    v.SetPosition(k.VECTOR2I_MM(10, 10))
    candidate = save(board, tmp_path)
    trial = run(
        "bulk_trial",
        session=start["session"],
        expected_revision=start["revision"],
        board=str(candidate),
        intent="Center the via on this synthetic land",
        target_ids=[finding["id"]],
    )
    assert finding["id"] in trial["disappeared"] and not trial["added"], trial
    assert trial["accepted"] and not trial["release_authority"], trial
    assert sha(path) == original
