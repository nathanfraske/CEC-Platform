"""Check full-width coverage and barrel contacts on saved native pours."""

import pytest

from cec_toolkit.pour_copper import audit_pour_copper


def test_full_width_coverage_and_island_contacts(tmp_path):
    pytest.importorskip("shapely", minversion="2.0")
    k = pytest.importorskip("pcbnew")
    board = k.BOARD()
    ground = k.NETINFO_ITEM(board, "GND")
    board.Add(ground)

    def xy(x, y):
        return k.VECTOR2I(k.FromMM(x), k.FromMM(y))

    outline = k.PCB_SHAPE(board)
    outline.SetShape(k.SHAPE_T_RECT)
    outline.SetStart(xy(0, 0))
    outline.SetEnd(xy(20, 15))
    outline.SetLayer(k.Edge_Cuts)
    board.Add(outline)

    def rectangle(left, top, right, bottom):
        return ((left, top), (right, top), (right, bottom), (left, bottom))

    def pour(bounds, hole=None):
        zone = k.ZONE(board)
        zone.SetLayer(k.F_Cu)
        zone.SetNet(ground)
        zone.SetPadConnection(k.ZONE_CONNECTION_FULL)
        zone.SetIslandRemovalMode(k.ISLAND_REMOVAL_MODE_NEVER)
        poly = zone.Outline()
        poly.NewOutline()
        for point in rectangle(*bounds):
            poly.Append(xy(*point))
        if hole is not None:
            hole_index = poly.NewHole(0)
            for x, y in rectangle(*hole):
                poly.Append(k.FromMM(x), k.FromMM(y), 0, hole_index)
        board.Add(zone)

    def trace(a, z, width, layer=k.F_Cu):
        track = k.PCB_TRACK(board)
        track.SetStart(xy(*a))
        track.SetEnd(xy(*z))
        track.SetLayer(layer)
        track.SetWidth(k.FromMM(width))
        track.SetNet(ground)
        board.Add(track)
        return track.m_Uuid.AsString()

    pour((1, 1, 10, 8), hole=(4, 3, 6, 5))
    pour((12, 1, 15, 4))
    pour((16, 6, 19, 9))
    covered = trace((2, 2), (8, 2), 0.2)
    trace((2, 1.05), (8, 1.05), 0.3)  # Centreline inside, outer copper outside.
    trace((2, 4), (8, 4), 0.2)  # The middle crosses the opening in the pour.
    trace((17, 7), (18, 8), 0.2, k.B_Cu)  # Same coordinates on the wrong foil.

    via = k.PCB_VIA(board)
    via.SetPosition(xy(13, 2))
    via.SetLayerPair(k.F_Cu, k.B_Cu)
    via.SetWidth(k.FromMM(0.55))
    via.SetDrill(k.FromMM(0.25))
    via.SetNet(ground)
    board.Add(via)
    via_id = via.m_Uuid.AsString()
    board.BuildConnectivity()
    k.ZONE_FILLER(board).Fill(board.Zones())
    path = tmp_path / "pour-copper.kicad_pcb"
    assert k.SaveBoard(str(path), board)

    report = audit_pour_copper(path, ["F.Cu", "B.Cu"])
    top = report["layers"]["F.Cu"]
    assert [row["uuid"] for row in top["tracks_covered"]] == [covered]
    loose = [row for row in top["filled_components"] if row["requires_review"]]
    assert len(loose) == 1 and loose[0]["bounds_mm"][0] >= 16
    assert any(row["attachments"] == [{"kind": "via", "uuid": via_id}]
               for row in top["filled_components"])
    assert report["layers"]["B.Cu"]["tracks_covered"] == []
