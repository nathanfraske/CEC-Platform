"""Physical regressions for opposing-face collisions and fail-closed pair treatment."""

from pathlib import Path
import sys
import tempfile
import unittest

import pcbnew as pcb

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import cec_bga_breakout as bga


class Fixture:
    def __init__(self):
        self.b = pcb.BOARD()
        self.b.SetCopperLayerCount(4)
        self.nets = {}
        for name in ("GND", "DATA", "LINK_P", "LINK_N", "VDD"):
            self.nets[name] = pcb.NETINFO_ITEM(self.b, name)
            self.b.Add(self.nets[name])
        self.front = self.footprint("U1", pcb.F_Cu)
        self.back = self.footprint("U2", pcb.B_Cu)
        for a, b in zip(((0, 0), (22, 0), (22, 22), (0, 22)), ((22, 0), (22, 22), (0, 22), (0, 0))):
            edge = pcb.PCB_SHAPE(self.b)
            edge.SetShape(pcb.SHAPE_T_SEGMENT)
            edge.SetStart(bga.vec(a))
            edge.SetEnd(bga.vec(b))
            edge.SetLayer(pcb.Edge_Cuts)
            self.b.Add(edge)
        z = pcb.ZONE(self.b)
        z.SetLayer(pcb.In1_Cu)
        z.SetNet(self.nets["GND"])
        z.Outline().NewOutline()
        for x, y in ((1, 1), (21, 1), (21, 21), (1, 21)):
            z.Outline().Append(pcb.FromMM(x), pcb.FromMM(y))
        self.b.Add(z)

    def footprint(self, ref, layer):
        fp = pcb.FOOTPRINT(self.b)
        fp.SetReference(ref)
        fp.SetLayer(layer)
        self.b.Add(fp)
        return fp

    def pad(self, fp, pin, net, xy, size=0.50):
        p = pcb.PAD(fp)
        p.SetAttribute(pcb.PAD_ATTRIB_SMD)
        p.SetNumber(pin)
        p.SetShape(pcb.PAD_SHAPE_CIRCLE)
        p.SetSize(bga.vec((size, size)))
        layers = pcb.LSET()
        layers.AddLayer(fp.GetLayer())
        p.SetLayerSet(layers)
        p.SetPosition(bga.vec(xy))
        if net:
            p.SetNet(self.nets[net])
        fp.Add(p)

    def via(self, net, xy, kind, first, last):
        v = pcb.PCB_VIA(self.b)
        v.SetViaType(kind)
        v.SetLayerPair(first, last)
        v.SetWidth(pcb.FromMM(0.28 if kind == pcb.VIATYPE_MICROVIA else 0.45))
        v.SetDrill(pcb.FromMM(0.10 if kind == pcb.VIATYPE_MICROVIA else 0.25))
        v.SetPosition(bga.vec(xy))
        v.SetNet(self.nets[net])
        self.b.Add(v)

    def line(self, net, layer, a, b):
        t = pcb.PCB_TRACK(self.b)
        t.SetLayer(layer)
        t.SetWidth(pcb.FromMM(0.17))
        t.SetNet(self.nets[net])
        t.SetStart(bga.vec(a))
        t.SetEnd(bga.vec(b))
        self.b.Add(t)

    def run(self, dest, extra=None):
        source = dest / "source.kicad_pcb"
        pcb.SaveBoard(str(source), self.b)
        policy = {
            "diameter_mm": 0.45,
            "drill_mm": 0.25,
            "reach_mm": 1.6,
            "default_width_mm": 0.17,
            "pair_perturbation_mm": 0.18,
            "direct_plane_nets": ["GND"],
        }
        policy.update(extra or {})
        return bga.convert(source, "U1", policy, dest / "candidate.kicad_pcb", dest / "report.json")


class TestBGABreakout(unittest.TestCase):
    def test_opposite_land_blocks_center_and_preserves_existing_mechanical(self):
        f = Fixture()
        f.pad(f.front, "A1", "GND", (9, 9))
        f.via("GND", (9, 9), pcb.VIATYPE_MICROVIA, pcb.F_Cu, pcb.In1_Cu)
        f.pad(f.back, "1", "VDD", (9, 9), 1.0)
        f.pad(f.front, "A2", "DATA", (12, 9))
        f.via("DATA", (12, 9), pcb.VIATYPE_THROUGH, pcb.F_Cu, pcb.B_Cu)
        f.pad(f.front, "B1", None, (9, 12))
        with tempfile.TemporaryDirectory() as tmp:
            r = f.run(Path(tmp))
            rows = {row["ball"]: row for row in r["rows"]}
            self.assertEqual(
                (3, 2, 2), (r["all_numbered_balls"], r["assigned_balls"], r["local_through_escapes"])
            )
            self.assertEqual(rows["B1"]["status"], "unassigned")
            self.assertEqual(rows["A2"]["status"], "existing_through")
            self.assertGreater(rows["A1"]["new_surface_length_mm"], 0.5 + 0.225)
            board = pcb.LoadBoard(str(Path(tmp) / "candidate.kicad_pcb"))
            self.assertFalse(
                any(
                    isinstance(t, pcb.PCB_VIA) and t.GetViaType() == pcb.VIATYPE_MICROVIA
                    for t in board.GetTracks()
                )
            )

    def test_pair_is_atomic_when_one_core_exit_is_blocked(self):
        f = Fixture()
        for pin, n, y in (("A1", "LINK_P", 7), ("B1", "LINK_N", 9)):
            f.pad(f.front, pin, n, (9, y))
            f.via(n, (9, y), pcb.VIATYPE_MICROVIA, pcb.F_Cu, pcb.In1_Cu)
            f.line(n, pcb.In1_Cu, (9, y), (9.6, y))
            f.via(n, (9.6, y), pcb.VIATYPE_BURIED, pcb.In1_Cu, pcb.In2_Cu)
            f.line(n, pcb.In2_Cu, (9.6, y), (13, y))
        f.pad(f.back, "1", "VDD", (9.6, 9), 3.0)
        with tempfile.TemporaryDirectory() as tmp:
            r = f.run(Path(tmp), {"reach_mm": 0.8})
            self.assertEqual(0, r["local_through_escapes"])
            self.assertEqual(2, r["native_board_vias_before_refill"]["laser"])
            self.assertTrue(any(row["status"] == "no_clear_site" for row in r["rows"]))

    def test_source_overwrite_rejected(self):
        policy = {
            "diameter_mm": 0.45,
            "drill_mm": 0.25,
            "reach_mm": 1.0,
            "default_width_mm": 0.17,
            "pair_perturbation_mm": 0.18,
        }
        with self.assertRaisesRegex(ValueError, "separate candidate"):
            bga.convert("master.kicad_pcb", "U1", policy, "master.kicad_pcb", "report.json")

    def test_tangent_corner_is_a_native_arc_and_shortens_right_angle(self):
        import math

        path, line, length, r = bga.rounded_path([(0, 0), (1, 0), (1, 1)], 0.30, 0.18)
        self.assertEqual([shape[0] for shape in path], ["L", "A", "L"])
        self.assertAlmostEqual(r, 0.3)
        self.assertAlmostEqual(length, 1.4 + math.pi * 0.3 / 2, places=6)
        self.assertLess(line.hausdorff_distance(bga.LineString([(0, 0), (1, 0), (1, 1)])), 0.13)

    def test_fresh_pair_preserves_symmetric_in_pad_escape(self):
        f = Fixture()
        f.pad(f.front, "A1", "LINK_P", (9, 8))
        f.pad(f.front, "B1", "LINK_N", (9, 9))
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            source = d / "source.kicad_pcb"
            pcb.SaveBoard(str(source), f.b)
            policy = {
                "diameter_mm": 0.45,
                "drill_mm": 0.25,
                "reach_mm": 1.5,
                "default_width_mm": 0.17,
                "pair_perturbation_mm": 0.05,
            }
            r = bga.convert(source, "U1", policy, d / "candidate.kicad_pcb", d / "report.json", "place")
            self.assertEqual(r["native_witness"]["through_escapes_traced_on_saved_copper"], 2)
            self.assertTrue(all(row["pair_differential_change_mm"] == 0 for row in r["rows"]))
            self.assertTrue(all(row["measured_saved_surface_mm"] == 0 for row in r["rows"]))

    def test_rotated_npth_is_checked_at_its_real_slot_edge(self):
        f = Fixture()
        hole = pcb.PAD(f.back)
        hole.SetAttribute(pcb.PAD_ATTRIB_NPTH)
        hole.SetShape(pcb.PAD_SHAPE_OVAL)
        hole.SetSize(bga.vec((2.0, 0.6)))
        hole.SetDrillShape(pcb.PAD_DRILL_SHAPE_OBLONG)
        hole.SetDrillSize(bga.vec((2.0, 0.6)))
        hole.SetOrientationDegrees(-45)
        hole.SetPosition(bga.vec((9, 9)))
        f.back.Add(hole)
        native = pcb.SHAPE_POLY_SET()
        hole.TransformHoleToPolygon(native, 0, 500, pcb.ERROR_OUTSIDE)
        slot = bga.polygon(native)
        site = next(
            (x / 100, y / 100)
            for x in range(770, 880, 5)
            for y in range(770, 880, 5)
            if 0.30 < slot.distance(bga.Point(x / 100, y / 100)) < 0.34
        )
        f.pad(f.front, "A1", "GND", site)
        f.via("GND", site, pcb.VIATYPE_MICROVIA, pcb.F_Cu, pcb.In1_Cu)
        with tempfile.TemporaryDirectory() as tmp:
            r = f.run(Path(tmp))
            self.assertEqual(r["local_through_escapes"], 1)
            gap = slot.distance(bga.Point(r["rows"][0]["new_via_mm"]))
            self.assertGreaterEqual(gap, 0.225 + 0.145)

    def test_pair_ribbon_penalizes_fanning_and_handles_in_pad(self):
        compact = bga.pair_space(bga.samples([(0, 0), (2, 0)], 9), bga.samples([(0, 1), (2, 1)], 9), 2, 2)
        broad = bga.pair_space(
            bga.samples([(0, 0), (2, -1)], 9), bga.samples([(0, 1), (2, 2)], 9), 5**0.5, 5**0.5
        )
        static = bga.pair_space(bga.samples([(0, 0)], 9), bga.samples([(0, 1)], 9), 0, 0)
        self.assertEqual(compact["separation_length_proxy_mm2"], 2.0)
        self.assertEqual(broad["via_pitch_mm"], 3.0)
        self.assertGreater(broad["separation_length_proxy_mm2"], compact["separation_length_proxy_mm2"])
        self.assertEqual(static["separation_length_proxy_mm2"], 0.0)

    def test_fixed_via_preserves_anchor_and_measures_return(self):
        f = Fixture()
        f.pad(f.front, "A1", "DATA", (8, 8))
        f.via("DATA", (8.6, 8), pcb.VIATYPE_THROUGH, pcb.F_Cu, pcb.B_Cu)
        f.via("GND", (8.6, 9.2), pcb.VIATYPE_THROUGH, pcb.F_Cu, pcb.B_Cu)
        fixed = next(t for t in f.b.GetTracks() if t.GetNetname() == "DATA")
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            src = d / "src.kicad_pcb"
            pcb.SaveBoard(str(src), f.b)
            policy = {
                "diameter_mm": 0.45,
                "drill_mm": 0.25,
                "reach_mm": 1.5,
                "default_width_mm": 0.17,
                "pair_perturbation_mm": 0.05,
                "fixed_entries_by_ball": {"A1": {"via_uuid": bga.key(fixed), "xy_mm": [8.6, 8.0]}},
            }
            report = bga.convert(src, "U1", policy, d / "chosen.kicad_pcb", d / "report.json", "place")
            row = report["rows"][0]
            self.assertEqual(row["via_action"], "share")
            self.assertEqual(report["native_board_vias_before_refill"]["through"], 2)
            self.assertAlmostEqual(row["nearest_return_through_mm"], 1.2)
            self.assertAlmostEqual(row["measured_saved_surface_mm"], 0.6)
            policy["fixed_entries_by_ball"]["A1"]["xy_mm"] = [8.7, 8.0]
            with self.assertRaisesRegex(ValueError, "Fixed through entry mismatch"):
                bga.convert(src, "U1", policy, d / "bad.kicad_pcb", d / "bad.json", "place")

    def test_equal_length_single_escapes_follow_the_nearer_return(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            for side in (-1, 1):
                f = Fixture()
                f.pad(f.front, "A1", "DATA", (10, 10))
                f.pad(f.back, "1", "VDD", (10, 10), 0.8)
                f.via("GND", (10 + 2 * side, 10), pcb.VIATYPE_THROUGH, pcb.F_Cu, pcb.B_Cu)
                src = d / f"src{side}.kicad_pcb"
                pcb.SaveBoard(str(src), f.b)
                policy = {
                    "diameter_mm": 0.45,
                    "drill_mm": 0.25,
                    "reach_mm": 1.4,
                    "default_width_mm": 0.17,
                    "pair_perturbation_mm": 0.05,
                    "return_distance_weight": 4.0,
                    "preferred_sites_by_ball": {"A1": [[9.0, 10.0], [11.0, 10.0]]},
                }
                report = bga.convert(
                    src, "U1", policy, d / f"chosen{side}.kicad_pcb", d / f"report{side}.json", "place"
                )
                self.assertGreater((report["rows"][0]["via_center_mm"][0] - 10) * side, 0.0)

    def test_same_net_cap_portal_is_detected_and_avoided(self):
        f = Fixture()
        f.pad(f.front, "A1", "DATA", (8, 8))
        f.via("DATA", (9, 8), pcb.VIATYPE_THROUGH, pcb.F_Cu, pcb.B_Cu)
        f.via("DATA", (10, 8), pcb.VIATYPE_THROUGH, pcb.F_Cu, pcb.B_Cu)
        f.line("DATA", pcb.F_Cu, (8, 8), (10, 8))
        graph = bga.CopperPaths(f.b)
        target = graph.vias["DATA", (10.0, 8.0)][0]
        tap = graph.vias["DATA", (9.0, 8.0)][0]
        fake = {
            "ball": "A1",
            "net": "DATA",
            "status": "existing_through",
            "escape_via_uuid": bga.key(target),
            "new_surface_length_mm": 2.0,
        }
        policy = {
            "diameter_mm": 0.45,
            "drill_mm": 0.25,
            "reach_mm": 3.0,
            "default_width_mm": 0.17,
            "pair_perturbation_mm": 0.15,
            "point_to_point_nets": ["DATA"],
            "fixed_entries_by_ball": {"A1": {"via_uuid": bga.key(target), "xy_mm": [10.0, 8.0]}},
        }
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            source = d / "tap.kicad_pcb"
            pcb.SaveBoard(str(source), f.b)
            result = bga.local_witness(source, "U1", [fake], policy)
            self.assertEqual(
                result["signals_touching_another_via_on_the_surface_path"][0]["contacts"][0]["uuid"],
                bga.key(tap),
            )
            trace = next(t for t in f.b.GetTracks() if not isinstance(t, pcb.PCB_VIA))
            f.b.Remove(trace)
            source = d / "open.kicad_pcb"
            pcb.SaveBoard(str(source), f.b)
            report = bga.convert(source, "U1", policy, d / "chosen.kicad_pcb", d / "report.json", "place")
            row = report["rows"][0]
            self.assertEqual(row["escape_via_uuid"], bga.key(target))
            self.assertEqual(row["incidental_same_net_via_contacts"], [])
            self.assertGreater(row["measured_saved_surface_mm"], 2.0)


if __name__ == "__main__":
    unittest.main()
