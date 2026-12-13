"""Exercise actual saved copper at a nearby but wrong-side stitch."""

import pytest

from cec_toolkit.return_paths import audit_fence, audit_return_paths


@pytest.fixture
def return_board(tmp_path):
    pytest.importorskip("shapely", minversion="2.0")
    k = pytest.importorskip("pcbnew")
    board = k.BOARD()
    board.SetCopperLayerCount(4)

    def xy(x, y):
        return k.VECTOR2I(k.FromMM(x), k.FromMM(y))

    def net(name):
        info = k.NETINFO_ITEM(board, name)
        board.Add(info)
        return info

    def via(info, x, y):
        item = k.PCB_VIA(board)
        item.SetPosition(xy(x, y))
        item.SetViaType(k.VIATYPE_THROUGH)
        item.SetLayerPair(k.F_Cu, k.B_Cu)
        item.SetWidth(k.FromMM(0.55))
        item.SetDrill(k.FromMM(0.25))
        item.SetNet(info)
        board.Add(item)
        return item.m_Uuid.AsString()

    def signal(name, x, y):
        info = net(name)
        via(info, x, y)
        for layer in (k.F_Cu, k.B_Cu):
            # The first 0.1 mm is within the signal antipad. Follow the tail.
            for a, b in ((x, x - 0.1), (x - 0.1, x - 2)):
                trace = k.PCB_TRACK(board)
                trace.SetStart(xy(a, y))
                trace.SetEnd(xy(b, y))
                trace.SetWidth(k.FromMM(0.15))
                trace.SetLayer(layer)
                trace.SetNet(info)
                board.Add(trace)

    def zone(layer, left, right, info):
        z = k.ZONE(board)
        z.SetLayer(layer)
        z.SetNet(info)
        z.SetPadConnection(k.ZONE_CONNECTION_FULL)
        z.SetLocalClearance(k.FromMM(0.2))
        z.SetMinThickness(k.FromMM(0.15))
        z.SetIslandRemovalMode(k.ISLAND_REMOVAL_MODE_NEVER)
        bounds = z.Outline()
        bounds.NewOutline()
        for x, y in ((left, 1), (right, 1), (right, 19), (left, 19)):
            bounds.Append(xy(x, y))
        board.Add(z)
        return z

    outline = k.PCB_SHAPE(board)
    outline.SetShape(k.SHAPE_T_RECT)
    outline.SetStart(xy(0, 0))
    outline.SetEnd(xy(20, 20))
    outline.SetLayer(k.Edge_Cuts)
    board.Add(outline)
    ground = net("GND")
    good = via(ground, 4, 6.85)
    wrong_side = via(ground, 10.95, 6)
    signal("SIG_OK", 4, 6)
    signal("SIG_SPLIT", 10, 6)
    signal("SIG_NO_STITCH", 7, 13)
    zone(k.In1_Cu, 1, 19, ground)
    zone(k.In2_Cu, 1, 10.25, ground)
    zone(k.In2_Cu, 10.6, 19, ground)
    board.BuildConnectivity()
    k.ZONE_FILLER(board).Fill(board.Zones())
    path = tmp_path / "return-paths.kicad_pcb"
    assert k.SaveBoard(str(path), board)
    return path, good, wrong_side


def test_stitch_uses_the_same_local_plane_component(return_board):
    path, good, wrong_side = return_board
    profile = dict(references={"F.Cu": ["In1.Cu"], "B.Cu": ["In2.Cu"]},
                   net_pattern="^SIG", max_via_distance_mm=1.5)
    report = audit_return_paths(path, profile)
    cases = {row["net"]: row for row in report["transitions"]}
    assert cases["SIG_OK"]["status"] == "stitched_reference"
    assert cases["SIG_OK"]["candidate_stitches"][0]["uuid"] == good
    assert cases["SIG_OK"]["local_halfwidth_mm"] == pytest.approx(1.775, abs=0.005)
    assert all(len(row["track_uuids"]) == 2 for row in cases["SIG_OK"]["launches"])
    assert cases["SIG_SPLIT"]["status"] == "no_local_copper_path"
    stitch = cases["SIG_SPLIT"]["candidate_stitches"][0]
    assert stitch["uuid"] == wrong_side
    assert {c["layer"] for c in stitch["contacts"]} == {"In1.Cu", "In2.Cu"}
    assert cases["SIG_NO_STITCH"]["status"] == "no_local_copper_path"
    assert cases["SIG_NO_STITCH"]["candidate_stitches"] == []
    assert audit_return_paths(path, profile) == report


def test_shared_foil_and_missing_reference_are_explicit(return_board):
    path, _, _ = return_board
    report = audit_return_paths(path, dict(references={"F.Cu": ["In1.Cu"], "B.Cu": ["In1.Cu"]},
                                           net_pattern="^SIG_NO", max_via_distance_mm=1.5))
    assert report["summary"]["by_status"] == {"shared_reference": 1}
    report = audit_return_paths(path, dict(references={"F.Cu": ["In1.Cu"]},
                                           net_pattern="^SIG_NO", max_via_distance_mm=1.5))
    assert report["summary"]["by_status"] == {"reference_mapping_missing": 1}
    report = audit_return_paths(path, dict(references={"F.Cu": ["B.Cu"], "B.Cu": ["In1.Cu"]},
                                           net_pattern="^SIG_NO", max_via_distance_mm=1.5))
    assert report["summary"]["by_status"] == {"reference_fill_missing": 1}


def test_fence_cannot_combine_disconnected_copper_islands(return_board):
    path, good, _ = return_board
    shared = dict(guard_layer="In2.Cu", return_layer="In1.Cu", reach_mm=.8)
    short = audit_fence(path, shared | dict(path_mm=[[3.8, 6.85], [4.2, 6.85]], max_gap_mm=.23))
    assert short["passes"]
    assert [r["via_uuid"] for r in short["stitches"]] == [good]
    split = audit_fence(path, shared | dict(path_mm=[[3., 6.5], [12., 6.5]], max_gap_mm=7.3))
    assert not split["passes"]
    assert len(split["stitches"]) == 1
    assert split["max_gap_mm"] > 7.3


def _pad_terminal_board(return_board, *, remove_backing=False, wrong_pad_net=False):
    """An actual flashed landing, not a fictitious track past the terminal."""
    k = pytest.importorskip('pcbnew')
    path, _, _ = return_board
    b = k.LoadBoard(str(path))
    signal = b.FindNet('SIG_OK')
    for track in list(b.GetTracks()):
        if not isinstance(track, k.PCB_VIA) and track.GetNetname() == 'SIG_OK' and track.GetLayer() == k.F_Cu:
            b.Remove(track)
    f = k.FOOTPRINT(b)
    f.SetReference('J_TERM')
    f.SetPosition(k.VECTOR2I(k.FromMM(4), k.FromMM(6)))
    p = k.PAD(f)
    p.SetNumber('1')
    p.SetAttribute(k.PAD_ATTRIB_SMD)
    p.SetShape(k.PAD_SHAPE_RECT)
    p.SetSize(k.VECTOR2I(k.FromMM(1.4), k.FromMM(.6)))
    p.SetLayerSet(k.PAD.SMDMask())
    p.SetPosition(f.GetPosition())
    p.SetNet(b.FindNet('GND') if wrong_pad_net else signal)
    f.Add(p)
    b.Add(f)
    if wrong_pad_net:
        t = k.PCB_TRACK(b)
        t.SetStart(f.GetPosition())
        t.SetEnd(k.VECTOR2I(k.FromMM(4.05), k.FromMM(6)))
        t.SetWidth(k.FromMM(.15))
        t.SetLayer(k.F_Cu)
        t.SetNet(signal)
        b.Add(t)
    if remove_backing:
        for zone in list(b.Zones()):
            if zone.GetLayer() == k.In1_Cu:
                b.Remove(zone)
        zone = k.ZONE(b)
        zone.SetLayer(k.In1_Cu)
        zone.SetNet(b.FindNet('GND'))
        zone.SetPadConnection(k.ZONE_CONNECTION_FULL)
        zone.SetLocalClearance(k.FromMM(.2))
        zone.SetMinThickness(k.FromMM(.15))
        zone.SetIslandRemovalMode(k.ISLAND_REMOVAL_MODE_NEVER)
        poly = zone.Outline()
        poly.NewOutline()
        for x, y in ((8, 1), (19, 1), (19, 19), (8, 19)):
            poly.Append(k.VECTOR2I(k.FromMM(x), k.FromMM(y)))
        b.Add(zone)
    b.BuildConnectivity()
    k.ZONE_FILLER(b).Fill(b.Zones())
    k.SaveBoard(str(path), b, True)
    return path


def _terminal_profile():
    return dict(references={'F.Cu': ['In1.Cu'], 'B.Cu': ['In2.Cu']},
                net_pattern='^SIG_OK$', max_via_distance_mm=1.5,
                terminal_pad_reach_mm=.65, terminal_pad_min_area_mm2=.02)


def test_profiled_pad_only_landing_uses_actual_native_pad_metal(return_board):
    path = _pad_terminal_board(return_board)
    strict = audit_return_paths(path, {k: v for k, v in _terminal_profile().items()
                                      if not k.startswith('terminal_')})
    assert strict['transitions'][0]['status'] == 'launch_evidence_missing'
    report = audit_return_paths(path, _terminal_profile())
    row = report['transitions'][0]
    assert row['status'] == 'stitched_reference'
    assert report['summary']['terminal_pad_launches'] == 1
    launch = next(r for r in row['launches'] if r['signal_layer'] == 'F.Cu')
    assert launch['status'] == 'pad_backed'
    assert launch['pad'] == 'J_TERM.1'
    assert launch['projected_area_mm2'] >= .02
    assert launch['nearest_backing_mm'] < .65
    assert audit_return_paths(path, _terminal_profile()) == report


def test_pad_landing_cannot_invent_missing_reference_copper(return_board):
    path = _pad_terminal_board(return_board, remove_backing=True)
    report = audit_return_paths(path, _terminal_profile())
    assert report['transitions'][0]['status'] == 'launch_evidence_missing'
    assert report['summary']['terminal_pad_launches'] == 0


def test_foreign_pad_cannot_be_used_as_a_signal_terminal(return_board):
    path = _pad_terminal_board(return_board, wrong_pad_net=True)
    report = audit_return_paths(path, _terminal_profile())
    assert not any(row['status'] in ('shared_reference', 'stitched_reference')
                   for row in report['transitions'])
    assert report['summary']['terminal_pad_launches'] == 0


def test_pad_assessment_requires_explicit_positive_geometry_limits(return_board):
    path, _, _ = return_board
    with pytest.raises(ValueError, match='Terminal-pad assessment'):
        audit_return_paths(path, _terminal_profile() | {'terminal_pad_min_area_mm2': 0})
