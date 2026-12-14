"""Replay copper pockets, ordinary tees, and a real two-foil short path."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

try:
    import pcbnew
except ImportError:  # pragma: no cover
    pcbnew = None


@unittest.skipIf(pcbnew is None, "pcbnew unavailable")
class TraceLoopsTest(unittest.TestCase):
    def setUp(self):
        self.board = pcbnew.BOARD()
        self.net = pcbnew.NETINFO_ITEM(self.board, "VTT_CMD")
        self.board.Add(self.net)

    def trace(self, a, b, *, layer=None, mid=None):
        trace = (pcbnew.PCB_ARC if mid else pcbnew.PCB_TRACK)(self.board)
        trace.SetNet(self.net)
        trace.SetStart(pcbnew.VECTOR2I_MM(*a))
        if mid:
            trace.SetMid(pcbnew.VECTOR2I_MM(*mid))
        trace.SetEnd(pcbnew.VECTOR2I_MM(*b))
        trace.SetWidth(pcbnew.FromMM(.18))
        trace.SetLayer(pcbnew.F_Cu if layer is None else layer)
        self.board.Add(trace)
        return trace

    def via(self, point):
        via = pcbnew.PCB_VIA(self.board)
        via.SetPosition(pcbnew.VECTOR2I_MM(*point))
        via.SetViaType(pcbnew.VIATYPE_THROUGH)
        via.SetLayerPair(pcbnew.F_Cu, pcbnew.B_Cu)
        via.SetWidth(pcbnew.FromMM(.45))
        via.SetDrill(pcbnew.FromMM(.20))
        via.SetNet(self.net)
        self.board.Add(via)
        return via

    def audit(self):
        from cec_route_loops import audit_board
        return audit_board(self.board)

    def test_arc_closes_inside_unsplit_straight_trace(self):
        trunk = self.trace((10, 10), (14, 10))
        arc = self.trace((11, 10.04), (13, 10.04), mid=(12, 10.75))
        report = self.audit()
        self.assertEqual(report["planar_count"], 1)
        self.assertEqual(report["cross_layer_count"], 0)
        loop, = report["planar"]
        self.assertEqual(loop["net"], "VTT_CMD")
        self.assertGreater(loop["enclosed_area_mm2"], .5)
        self.assertEqual(set(loop["track_uuids"]), {t.m_Uuid.AsString() for t in (trunk, arc)})
        self.assertFalse(loop["retirement_or_shortcut_authorized"])

    def test_shared_ends_and_copper_width_do_not_turn_a_tee_into_a_loop(self):
        self.trace((11, 10), (13, 10))
        self.trace((12, 10), (12, 11))
        self.trace((12, 10.04), (12.03, 10.8))
        self.via((12, 11))
        report = self.audit()
        self.assertEqual(report["planar_count"], 0)
        self.assertEqual(report["cross_layer_count"], 0)

    def test_two_barrels_are_required_to_close_a_two_foil_path(self):
        self.trace((10, 10), (14, 10))
        self.trace((10, 10), (10, 11), layer=pcbnew.B_Cu)
        self.trace((10, 11), (14, 11), layer=pcbnew.B_Cu)
        self.trace((14, 11), (14, 10), layer=pcbnew.B_Cu)
        first = self.via((10, 10))
        self.assertEqual(self.audit()["cross_layer_count"], 0)
        second = self.via((14, 10))
        report = self.audit()
        self.assertEqual(report["planar_count"], 0)
        loop, = report["cross_layer"]
        self.assertEqual(set(loop["layers"]), {"F.Cu", "B.Cu"})
        self.assertEqual(set(loop["barrel_uuids"]), {v.m_Uuid.AsString() for v in (first, second)})

    def test_pad_pocket_keeps_its_tracks_and_separate_saved_fill_witness(self):
        # Two unequal strokes meet the same roundrect off center on one edge.
        import pcbnew as k
        from cec_route_quality import analyze_board

        a = self.trace((103.570254, 70.340641), (103.291641, 70.619254))
        b = self.trace((103.570254, 70.340641), (103.570254, 70.740641))
        a.SetWidth(190000)
        b.SetWidth(160000)
        fp = k.FOOTPRINT(self.board)
        fp.SetReference("U11")
        self.board.Add(fp)
        p = k.PAD(fp)
        p.SetNumber("8")
        p.SetNet(self.net)
        p.SetAttribute(k.PAD_ATTRIB_SMD)
        p.SetLayerSet(k.LSET.FrontMask())
        p.SetShape(k.PAD_SHAPE_ROUNDRECT)
        p.SetRoundRectRadiusRatio(.25)
        p.SetSize(k.VECTOR2I(500000, 250000))
        p.SetPosition(k.VECTOR2I(103570254, 70740641))
        fp.Add(p)
        loop, = analyze_board(self.board)["trace_loops"]["planar"]
        self.assertEqual(loop["pads"], ["U11.8"])
        self.assertAlmostEqual(loop["enclosed_area_mm2"], .00183921, places=6)
        self.assertEqual(loop["saved_fill"]["status"], "no_same_net_zone")
        self.assertIn(p.m_Uuid.AsString(), loop["native_uuids"])

        z = k.ZONE(self.board)
        z.SetNet(self.net)
        z.SetLayer(k.F_Cu)
        self.board.Add(z)

        def square(target, left):
            target.NewOutline()
            for x, y in ((left, 70), (104, 70), (104, 71), (left, 71)):
                target.Append(k.VECTOR2I_MM(x, y))

        square(z.Outline(), 103)
        for left, expected in [(103.52, "clear_of_saved_fill"), (103.48, "coverage_unproved"),
                               (103, "covered")]:
            fill = k.SHAPE_POLY_SET()
            square(fill, left)
            z.SetFilledPolysList(k.F_Cu, fill)
            z.SetIsFilled(True)
            z.SetNeedRefill(False)
            witness, = self.audit()["planar"]
            self.assertEqual(witness["saved_fill"]["status"], expected)
            self.assertFalse(witness["retirement_or_shortcut_authorized"])
        z.SetNeedRefill(True)
        stale = self.audit()
        self.assertFalse(stale["complete"])
        self.assertEqual(stale["planar"][0]["saved_fill"]["reason"], "missing_or_stale_fill")

    def test_whole_board_route_craft_exposes_review(self):
        from cec_route_quality import analyze_board
        self.trace((10, 10), (11, 10))
        self.trace((11, 10), (11, 11))
        self.trace((11, 11), (10, 11))
        self.trace((10, 11), (10, 10))
        report = analyze_board(self.board)
        self.assertEqual(report["trace_loops"]["planar_count"], 1)
        self.assertEqual(report["blocking_count"], 0)
        self.assertIsNone(analyze_board(self.board, track_uuid_scope=set())["trace_loops"])
