"""Exercise a bare same-layer trace tail beyond a wider supply trunk."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

try:
    import pcbnew
    from cec_route_quality import analyze_board
except ImportError:  # pragma: no cover
    pcbnew = None


@unittest.skipIf(pcbnew is None, "pcbnew unavailable")
class TraceOvershootTest(unittest.TestCase):
    def setUp(self):
        self.board = pcbnew.BOARD()
        self.net = pcbnew.NETINFO_ITEM(self.board, "VIN_5V", 1)
        self.board.Add(self.net)
        self.trunk = self.track((15, 20), (25, 20), .4)
        self.track((15, 20), (15, 21), .4)
        self.track((25, 20), (25, 21), .4)

    def track(self, a, b, width, layer=None):
        trace = pcbnew.PCB_TRACK(self.board)
        trace.SetNet(self.net)
        trace.SetStart(pcbnew.VECTOR2I_MM(*a))
        trace.SetEnd(pcbnew.VECTOR2I_MM(*b))
        trace.SetWidth(pcbnew.FromMM(width))
        trace.SetLayer(pcbnew.F_Cu if layer is None else layer)
        self.board.Add(trace)
        return trace

    def overshoots(self, **options):
        report = analyze_board(self.board, **options)
        result = [row for row in report["issues"] if row["type"] == "trace_overshoot_stub"]
        self.assertEqual(len(result), report["trace_overshoot_stub_count"])
        return result

    def test_interior_intersection_with_a_free_tip(self):
        branch = self.track((20, 18), (20, 20.35), .18)
        # The opposite end serves a track to a landing outside the crop.
        self.track((20, 18), (22, 18), .18)
        uid = self.trunk.m_Uuid.AsString()
        rows = self.overshoots(critical_nets=["VIN_5V"], track_uuid_scope={uid})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["track_uuid"], branch.m_Uuid.AsString())
        self.assertEqual(rows[0]["terminal_mm"], [20, 20.35])
        self.assertAlmostEqual(rows[0]["exposed_centerline_mm"], .15, places=3)
        self.assertAlmostEqual(rows[0]["exposed_tip_mm"], .24, places=3)
        self.assertEqual(rows[0]["severity"], "blocking")
        self.assertFalse(rows[0]["retirement_or_shortcut_authorized"])

    def test_tip_covered_by_trunk_and_different_foil_crossing(self):
        self.track((20, 18), (20, 20.12), .1)
        self.track((22, 18), (22, 23), .1, pcbnew.B_Cu)
        self.track((20, 18), (22, 18), .1)
        self.assertEqual(self.overshoots(), [])

    def test_round_cap_can_protrude_while_its_center_is_covered(self):
        self.track((20, 18), (20, 20.19), .18)
        self.track((20, 18), (22, 18), .18)
        rows = self.overshoots()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["exposed_centerline_mm"], 0)
        self.assertAlmostEqual(rows[0]["exposed_tip_mm"], .08, places=3)

    def test_split_at_trunk_still_leaves_the_same_tip(self):
        self.track((20, 18), (20, 20), .18)
        self.track((20, 18), (22, 18), .18)
        self.track((20, 20), (20, 20.35), .18)
        rows = self.overshoots()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["terminal_mm"], [20, 20.35])
        self.assertAlmostEqual(rows[0]["exposed_tip_mm"], .24, places=3)

    def test_real_via_landing_is_not_a_tail(self):
        self.track((20, 18), (20, 20.35), .18)
        self.track((20, 18), (22, 18), .18)
        via = pcbnew.PCB_VIA(self.board)
        via.SetPosition(pcbnew.VECTOR2I_MM(20, 20.35))
        via.SetViaType(pcbnew.VIATYPE_THROUGH)
        via.SetLayerPair(pcbnew.F_Cu, pcbnew.B_Cu)
        via.SetWidth(pcbnew.FromMM(.5))
        via.SetDrill(pcbnew.FromMM(.25))
        via.SetNet(self.net)
        self.board.Add(via)
        self.assertEqual(self.overshoots(), [])


if __name__ == "__main__":
    unittest.main()
