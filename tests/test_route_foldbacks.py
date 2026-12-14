"""Native two-foil detours, parallel feeds and review-only receiving evidence."""

import json

import pytest

import cec_route_foldbacks as folds
from cec_route_quality import analyze_board

k = pytest.importorskip("pcbnew")


@pytest.fixture
def board():
    b = k.BOARD()
    b.SetCopperLayerCount(6)
    b.Add(k.NETINFO_ITEM(b, "BUS"))
    return b


def route(b, layer, *points, width=0.5):
    for a, z in zip(points, points[1:]):
        t = k.PCB_TRACK(b)
        t.SetNet(b.FindNet("BUS"))
        t.SetLayer(layer)
        t.SetWidth(k.FromMM(width))
        t.SetStart(k.VECTOR2I_MM(*a))
        t.SetEnd(k.VECTOR2I_MM(*z))
        b.Add(t)


def via(b, point):
    v = k.PCB_VIA(b)
    v.SetNet(b.FindNet("BUS"))
    v.SetViaType(k.VIATYPE_THROUGH)
    v.SetLayerPair(k.F_Cu, k.B_Cu)
    v.SetPosition(k.VECTOR2I_MM(*point))
    v.SetWidth(k.FromMM(0.5))
    v.SetDrill(k.FromMM(0.2))
    b.Add(v)
    return v


def pad(b, ref, point, front=True):
    fp = k.FOOTPRINT(b)
    fp.SetReference(ref)
    b.Add(fp)
    p = k.PAD(fp)
    p.SetNumber("1")
    p.SetAttribute(k.PAD_ATTRIB_SMD)
    p.SetLayerSet(k.LSET.FrontMask() if front else k.LSET.BackMask())
    p.SetSize(k.VECTOR2I_MM(1, 1))
    p.SetPosition(k.VECTOR2I_MM(*point))
    p.SetNet(b.FindNet("BUS"))
    fp.Add(p)
    return p


def simple(b):
    route(b, k.F_Cu, (16, 10), (10, 10))
    route(b, k.B_Cu, (10, 10), (16, 10))
    pad(b, "J1", (16, 10))
    pad(b, "J2", (16, 10), False)
    return via(b, (10, 10))


def zone(b, spans):
    z = k.ZONE(b)
    z.SetNet(b.FindNet("BUS"))
    z.SetLayer(k.F_Cu)
    filled = k.SHAPE_POLY_SET()
    for shape, runs in [(z.Outline(), [(9, 17)]), (filled, spans)]:
        for a, bx in runs:
            shape.NewOutline()
            for x, y in ((a, 9), (bx, 9), (bx, 11), (a, 11)):
                shape.Append(k.VECTOR2I_MM(x, y))
    z.SetFilledPolysList(k.F_Cu, filled)
    z.SetIsFilled(True)
    b.Add(z)
    z.SetNeedRefill(False)
    return z


def test_atx_inner_layer_jogs_and_long_trunk(board):
    # The 0.3 mm entry tracks overlap their neighbors even when omitted.
    # Follow the real elbows and retain the trunk beyond the common run.
    turn = (54.3, 10.1)
    v = via(board, turn)
    v.SetLocked(True)
    route(board, k.In1_Cu, turn, (54, 10.1), (50.7, 13.4), (50.7, 28.1))
    route(
        board,
        k.In4_Cu,
        (47.8, 17.6),
        (49.6, 17.6),
        (50.7, 16.5),
        (50.7, 13.6),
        (52.8, 11.5),
        (52.8, 11.3),
        (54, 10.1),
        turn,
    )
    via(board, (50.7, 28.1))
    via(board, (47.8, 17.6))
    pad(board, "U5", (50.7, 28.1))
    pad(board, "RS2", (47.8, 17.6))
    pad(board, "NC", (54, 35))  # Disconnected despite the same net name.
    before = [t.m_Uuid.AsString() for t in board.GetTracks()]
    report = folds.audit_board(board, net="BUS")
    assert report == folds.audit_board(board, net="BUS")
    assert report["complete"] and not report["release_authority"]
    (row,) = report["candidates"]
    assert row["status"] == "series" and row["locked"]
    assert row["via_uuid"] == v.m_Uuid.AsString() and row["at_mm"] == list(turn)
    assert row["layer_ids"] == [k.In1_Cu, k.In4_Cu]
    assert row["ends_mm"] == [[50.7, 16.5]] * 2
    assert row["combined_length_mm"] == pytest.approx(16.13381)
    assert len(row["track_uuids"]) == 8
    assert [[p["pad"] for p in side] for side in row["terminal_witnesses"]] == [["U5.1"], ["RS2.1"]]
    assert not row["retirement_or_shortcut_authorized"]
    assert before == [t.m_Uuid.AsString() for t in board.GetTracks()]


def test_unequal_widths_reversed_elbow_and_duplicate_pad_numbers(board):
    turn = (48.68, 34.18)
    via(board, turn)
    route(board, k.F_Cu, turn, (52.2, 30.66), width=0.23)
    route(board, k.B_Cu, (51.3, 31.6), (48.72, 34.18), turn)
    pad(board, "J1", (52.2, 30.66))
    pad(board, "J2", (51.3, 31.6), False)
    pad(board, "J2", (50.98, 31.92), False)
    (row,) = folds.audit_board(board)["candidates"]
    assert row["status"] == "series"
    assert row["combined_length_mm"] == pytest.approx(7.377342)
    witnesses = row["terminal_witnesses"][1]
    assert {t["pad"] for t in witnesses} == {"J2.1"}
    assert len({t["uuid"] for t in witnesses}) == 2


def test_off_axis_barrel_connected_only_through_saved_fill(board):
    simple(board)
    via(board, (16, 10.8))
    route(board, k.B_Cu, (16, 10), (16, 10.8))
    assert folds.audit_board(board)["series_count"] == 1
    zone(board, [(15, 17)])
    (row,) = folds.audit_board(board)["candidates"]
    assert row["reason"] == "via_bypassed"
    assert row["status"] == "alternate_path"


def test_unknown_net_and_unavailable_native_evidence(board, monkeypatch):
    simple(board)
    with pytest.raises(ValueError, match="unknown_foldback_net"):
        folds.audit_board(board, net="TYPO")
    monkeypatch.setattr(k.CONNECTIVITY_DATA, "Add", lambda *_: False)
    report = folds.audit_board(board)
    assert not report["complete"] and report["unverified_count"] == 1
    assert report["candidates"][0]["reason"] == "native_connectivity_rejected_item"


def test_parallel_feed_stays_out_of_series(board):
    simple(board)
    via(board, (16, 10))
    report = folds.audit_board(board)
    assert report["alternate_path_count"] == 2 and report["series_count"] == 0
    assert {r["reason"] for r in report["candidates"]} == {"via_bypassed"}


@pytest.mark.parametrize("split", [False, True])
def test_saved_fill_can_bypass_a_leg_but_a_split_in_the_same_zone_cannot(board, split):
    simple(board)
    z = zone(board, [(9, 12), (14, 17)] if split else [(9, 17)])
    fill = z.GetFilledPolysList(k.F_Cu)
    before = fill.Format(), fill.IsTriangulationUpToDate()
    (row,) = folds.audit_board(board)["candidates"]
    assert (fill.Format(), fill.IsTriangulationUpToDate()) == before
    if split:
        assert row["status"] == "series"
    else:
        assert row["status"] == "alternate_path" and row["reason"] == "leg_bypassed"


def test_detour_midpoint_bypassed_even_though_long_trunk_still_required(board):
    route(board, k.F_Cu, (10, 10), (26, 10))
    route(board, k.B_Cu, (10, 10), (16, 10))
    pad(board, "J1", (26, 10))
    pad(board, "J2", (16, 10), False)
    via(board, (10, 10))
    zone(board, [(9, 17)])
    (row,) = folds.audit_board(board)["candidates"]
    assert row["status"] == "alternate_path" and row["reason"] == "leg_bypassed"


def test_no_terminal_on_other_foil(board):
    route(board, k.F_Cu, (10, 10), (16, 10))
    route(board, k.B_Cu, (10, 10), (16, 10))
    via(board, (10, 10))
    pad(board, "J1", (16, 10))
    pad(board, "J2", (19, 10), False)
    (row,) = folds.audit_board(board)["candidates"]
    assert row["status"] == "no_terminal_pair"


@pytest.mark.parametrize("end", [(4, 10), (10, 16), (16, 11), (11.99, 10)])
def test_forward_divergent_and_short_routes_are_out_of_scope(board, end):
    route(board, k.F_Cu, (10, 10), (16, 10))
    route(board, k.B_Cu, (10, 10), end)
    via(board, (10, 10))
    assert folds.audit_board(board)["candidate_count"] == 0


def test_stop_at_tee_before_matched_run(board):
    route(board, k.F_Cu, (10, 10), (11, 10), (16, 10))
    route(board, k.F_Cu, (11, 10), (11, 16))
    route(board, k.B_Cu, (10, 10), (16, 10))
    via(board, (10, 10))
    assert folds.audit_board(board)["candidate_count"] == 0


@pytest.mark.parametrize("stale", [True, False])
def test_missing_or_dirty_fill_is_unknown(board, stale):
    simple(board)
    z = zone(board, [(9, 17)])
    z.SetIsFilled(stale)
    z.SetNeedRefill(stale)
    report = folds.audit_board(board)
    assert not report["complete"] and not report["series_count"]
    assert report["candidates"][0]["reason"] == "saved_fill_unavailable_or_stale"


@pytest.mark.parametrize("limited", [False, True])
def test_whole_board_review_queue_and_plan(board, tmp_path, monkeypatch, limited):
    from cec_toolkit.paths import sha
    from cec_toolkit.review import review

    simple(board)
    if limited:
        monkeypatch.setattr(folds, "MAX_GRAPH_ITEMS", 1)
    path = tmp_path / "fixture.kicad_pcb"
    k.SaveBoard(str(path), board)
    digest = sha(path)
    saved = k.LoadBoard(str(path))
    craft = analyze_board(saved)
    assert "cec_route_foldbacks.py" in craft["policy_identity"]["modules"]
    assert craft["craft_ok"] and craft["blocking_count"] == 0
    assert analyze_board(saved, track_uuid_scope=set())["series_foldbacks"] is None
    craft["board_sha256"] = digest
    result = dict(
        board=str(path),
        checked_board_sha256=digest,
        state="native_checks_passed",
        outstanding_checks=[],
    )
    review(tmp_path, result, tmp_path, {}, None, craft, dict(board_sha256=digest, complete=True))
    queue = json.loads((tmp_path / "repair-queue.json").read_text())
    plan = json.loads((tmp_path / "repair-plan.json").read_text())
    rule = "interlayer_foldback_unverified" if limited else "interlayer_series_foldback"
    (row,) = [r for r in queue["rows"] if r["rule"] == rule]
    (action,) = [r for r in plan["actions"] if r["rule"] == rule]
    assert row["evidence"]["via_uuid"] in row["native_ids"]
    assert action["target_ids"] == [row["id"]]
    assert result["repair_queue"]["by_rule"][rule] == 1
    if limited:
        assert not craft["series_foldbacks"]["complete"]
        assert "native_cut_budget_exhausted" in action["detail"]
    else:
        assert "12.000 mm" in action["detail"] and "J2.1" in action["detail"]
    assert not queue["release_authority"] and sha(path) == digest
