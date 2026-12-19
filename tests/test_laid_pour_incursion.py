#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Teeth for the actual laid-pour incursion checker."""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import pcbnew  # noqa: E402
import cec_constraints as C  # noqa: E402
import cec_fab_profile as FAB  # noqa: E402
import cec_fr as FR  # noqa: E402
import cec_slab_pour as SLAB  # noqa: E402
import cec_fresh_wave as WAVE  # noqa: E402
import cec_pour_clearance as CLEAR  # noqa: E402


def _board():
    board = pcbnew.BOARD()
    board.SetCopperLayerCount(2)
    power = pcbnew.NETINFO_ITEM(board, "PWR")
    signal = pcbnew.NETINFO_ITEM(board, "SIG")
    board.Add(power)
    board.Add(signal)
    zone = pcbnew.ZONE(board)
    zone.SetNet(power)
    zone.SetLayer(pcbnew.F_Cu)
    zone.SetZoneName("overunder:PWR")
    outline = zone.Outline()
    outline.NewOutline()
    for x, y in ((0, 0), (10, 0), (10, 10), (0, 10)):
        outline.Append(pcbnew.VECTOR2I_MM(x, y))
    board.Add(zone)
    return board, power, signal


class TestLaidPourIncursion(unittest.TestCase):
    def test_checker_is_reachable_from_normal_constraint_runs(self):
        check_id = "no-incursion-in-laid-pour"
        self.assertIn(check_id, C.CHECKERS)
        self.assertTrue(any(row.id == check_id for row in C.REGISTRY))

    def test_checker_returns_normal_na_tuple_not_an_error_shape(self):
        board = pcbnew.BOARD()
        state, detail = C._chk_laid_pour_incursion(board, board, {})[:2]
        self.assertIsNone(state)
        self.assertIn("no reserved", detail)

    def test_checker_fails_on_detected_incursion(self):
        board, _power, signal = _board()
        track = pcbnew.PCB_TRACK(board)
        track.SetNet(signal)
        track.SetLayer(pcbnew.F_Cu)
        track.SetStart(pcbnew.VECTOR2I_MM(2, 5))
        track.SetEnd(pcbnew.VECTOR2I_MM(8, 5))
        track.SetWidth(pcbnew.FromMM(0.25))
        board.Add(track)
        state, detail = C._chk_laid_pour_incursion(board, board, {})[:2]
        self.assertFalse(state)
        self.assertIn("inside pour", detail)

    def test_wide_track_edge_is_detected_when_centerline_is_outside(self):
        board, _power, signal = _board()
        track = pcbnew.PCB_TRACK(board)
        track.SetNet(signal)
        track.SetLayer(pcbnew.F_Cu)
        track.SetStart(pcbnew.VECTOR2I_MM(-0.4, 1))
        track.SetEnd(pcbnew.VECTOR2I_MM(-0.4, 9))
        track.SetWidth(pcbnew.FromMM(1.0))
        board.Add(track)
        report = C.laid_pour_incursion_summary(board)
        self.assertEqual(report["n_tracks"], 1)

    def test_actual_via_diameter_is_detected_when_center_is_outside(self):
        board, _power, signal = _board()
        via = pcbnew.PCB_VIA(board)
        via.SetNet(signal)
        via.SetPosition(pcbnew.VECTOR2I_MM(-0.4, 5))
        via.SetWidth(pcbnew.FromMM(1.0))
        via.SetDrill(pcbnew.FromMM(0.3))
        via.SetLayerPair(pcbnew.F_Cu, pcbnew.B_Cu)
        board.Add(via)
        report = C.laid_pour_incursion_summary(board)
        self.assertEqual(report["n_vias"], 1)

    def test_swept_arc_enters_reservation_with_both_ends_and_chord_outside(self):
        board, _power, signal = _board()
        arc = pcbnew.PCB_ARC(board)
        arc.SetNet(signal)
        arc.SetLayer(pcbnew.F_Cu)
        arc.SetWidth(pcbnew.FromMM(0.4))
        arc.SetStart(pcbnew.VECTOR2I_MM(-2, 1))
        arc.SetMid(pcbnew.VECTOR2I_MM(-0.1, 5))
        arc.SetEnd(pcbnew.VECTOR2I_MM(-2, 9))
        board.Add(arc)
        report = C.laid_pour_incursion_summary(board)
        self.assertEqual(report["n_tracks"], 1)
        hit, = report["items"]
        self.assertEqual(hit["kind"], "arc")
        self.assertEqual(hit["uuid"], arc.m_Uuid.AsString())
        self.assertEqual(hit["zone_uuid"], next(iter(board.Zones())).m_Uuid.AsString())
        blocked = CLEAR.evacuate_board(board, "arc", authority="laid", protected_nets=["SIG"])
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["blocked_items"][0]["shape"], "arc")
        boxes = [("power", pcbnew.F_Cu, 0, 10, 0, 10)]
        with patch.object(C, "_derive_pour_boxes", return_value=(boxes, set())):
            tracks, vias = C._foreign_pour_records(board, "arc")
            self.assertFalse(vias)
            self.assertEqual([r["uuid"] for r in tracks], [hit["uuid"]])
            self.assertEqual(tracks[0]["kind"], "arc")
            arc.SetWidth(pcbnew.FromMM(0.1))
            self.assertEqual(C._foreign_pour_records(board, "arc"), ([], []))
        with (patch.object(C, "_netclass_rules",
                           return_value=({"Default": {"track_width": 0.2}}, lambda net: "Default")),
              patch.object(C, "_legal_neckdown_uuids", return_value=set())):
            ok, detail, rows = C._chk_netclass_geom(board, "arc", {})
            self.assertFalse(ok, detail)
            self.assertEqual(rows[0]["uuids"], [hit["uuid"]])
        arc.SetWidth(pcbnew.FromMM(0.4))
        arc.SetLayer(pcbnew.B_Cu)
        self.assertEqual(C.laid_pour_incursion_summary(board)["n_tracks"], 0)

    def test_every_route_is_checked_before_removal_including_duplicate_ids(self):
        board, _, signal = _board()
        for i in range(61):
            track = pcbnew.PCB_TRACK(board)
            track.SetNet(signal)
            track.SetLayer(pcbnew.F_Cu)
            track.SetStart(pcbnew.VECTOR2I_MM(1, 1 + i / 10))
            track.SetEnd(pcbnew.VECTOR2I_MM(2, 1 + i / 10))
            track.SetWidth(pcbnew.FromMM(0.05))
            board.Add(track)
        self.assertEqual(len(CLEAR._laid_summary(board)["items"]), 61)
        duplicate = pcbnew.PCB_TRACK(board)
        duplicate.SetNet(signal)
        duplicate.SetLayer(pcbnew.B_Cu)
        duplicate.SetStart(pcbnew.VECTOR2I_MM(3, 3))
        duplicate.SetEnd(pcbnew.VECTOR2I_MM(4, 3))
        duplicate.SetWidth(pcbnew.FromMM(0.05))
        board.Add(duplicate)
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "duplicate.kicad_pcb"
            pcbnew.PCB_IO_KICAD_SEXPR().SaveBoard(str(path), board)
            shared = track.m_Uuid.AsString()
            path.write_text(path.read_text().replace(duplicate.m_Uuid.AsString(), shared))
            bad = pcbnew.LoadBoard(str(path))
            result = CLEAR.evacuate_board(bad, str(path), authority="laid")
            self.assertFalse(result["ok"])
            self.assertEqual(result["ambiguous_uuids"], [shared])
            self.assertEqual(len(bad.GetTracks()), 62)

    def test_own_net_copper_is_not_an_incursion(self):
        board, power, _signal = _board()
        track = pcbnew.PCB_TRACK(board)
        track.SetNet(power)
        track.SetLayer(pcbnew.F_Cu)
        track.SetStart(pcbnew.VECTOR2I_MM(1, 5))
        track.SetEnd(pcbnew.VECTOR2I_MM(9, 5))
        track.SetWidth(pcbnew.FromMM(1.0))
        board.Add(track)
        report = C.laid_pour_incursion_summary(board)
        self.assertEqual((report["n_parts"], report["n_tracks"], report["n_vias"]),
                         (0, 0, 0))

    def test_post_route_guard_refuses_foreign_laid_pour_incursion(self):
        board, power, signal = _board()
        start = pcbnew.VECTOR2I_MM(2, 5)
        end = pcbnew.VECTOR2I_MM(8, 5)
        self.assertFalse(FR._tap_foreign_clear(
            board, start, end, pcbnew.FromMM(0.25), pcbnew.F_Cu,
            pcbnew.FromMM(0.2), {signal.GetNetCode()}))
        self.assertTrue(FR._tap_foreign_clear(
            board, start, end, pcbnew.FromMM(0.25), pcbnew.F_Cu,
            pcbnew.FromMM(0.2), {power.GetNetCode()}))
        self.assertFalse(FR._via_spot_clear(
            board, pcbnew.VECTOR2I_MM(5, 5), pcbnew.FromMM(0.6),
            pcbnew.FromMM(0.2), {signal.GetNetCode()},
            drill_nm=pcbnew.FromMM(0.3), net_code=signal.GetNetCode()))

    def test_ground_like_zone_name_cannot_waive_non_ground_power_protection(self):
        board, _power, signal = _board()
        zone = next(iter(board.Zones()))
        zone.SetZoneName('GND Plane misleading name')
        start, end = pcbnew.VECTOR2I_MM(2, 5), pcbnew.VECTOR2I_MM(8, 5)
        for cache in (None, {}):
            self.assertFalse(FR._tap_foreign_clear(
                board, start, end, pcbnew.FromMM(.25), pcbnew.F_Cu,
                pcbnew.FromMM(.2), {signal.GetNetCode()}, foreign_cache=cache))
        track = pcbnew.PCB_TRACK(board); track.SetNet(signal); track.SetLayer(pcbnew.F_Cu)
        track.SetWidth(pcbnew.FromMM(.25)); track.SetStart(start); track.SetEnd(end)
        board.Add(track)
        self.assertEqual(C.laid_pour_incursion_summary(board)['n_tracks'], 1)

    def test_cached_zone_collision_failure_is_refused_not_a_clear_route(self):
        class UnsupportedShape:
            def Collide(self, *_args):
                raise RuntimeError('native shape unavailable')
        rows = [(UnsupportedShape(), None, None, 0)]
        self.assertFalse(FR._snapshot_foreign_clear(
            pcbnew.VECTOR2I_MM(2, 5), pcbnew.VECTOR2I_MM(8, 5),
            pcbnew.FromMM(.25), pcbnew.FromMM(.2), rows, []))

    def test_overunder_source_outline_is_clipped_around_foreign_pad(self):
        from shapely.geometry import Point, Polygon

        board, power, signal = _board()
        footprint = pcbnew.FOOTPRINT(board)
        footprint.SetReference("U1")
        foreign = pcbnew.PAD(footprint)
        foreign.SetNumber("1")
        foreign.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
        foreign.SetShape(pcbnew.PAD_SHAPE_RECT)
        foreign.SetSize(pcbnew.VECTOR2I_MM(1, 1))
        foreign.SetPosition(pcbnew.VECTOR2I_MM(5, 5))
        foreign.SetLayerSet(pcbnew.PAD.SMDMask())
        foreign.SetNet(signal)
        footprint.Add(foreign)
        own = pcbnew.PAD(footprint)
        own.SetNumber("2")
        own.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
        own.SetShape(pcbnew.PAD_SHAPE_RECT)
        own.SetSize(pcbnew.VECTOR2I_MM(1, 1))
        own.SetPosition(pcbnew.VECTOR2I_MM(2, 2))
        own.SetLayerSet(pcbnew.PAD.SMDMask())
        own.SetNet(power)
        footprint.Add(own)
        board.Add(footprint)
        pours = [{"net": "PWR", "layer": "F.Cu",
                  "polygon": [(0, 0), (10, 0), (10, 10), (0, 10)]}]

        revised, clipped = SLAB._clip_pours_around_foreign_copper(
            board, pours)
        shapes = [Polygon(row["polygon"], row.get("holes") or ())
                  for row in revised]

        self.assertEqual(clipped, 1)
        self.assertFalse(any(shape.covers(Point(5, 5)) for shape in shapes))
        self.assertTrue(any(shape.covers(Point(2, 2)) for shape in shapes))
        for shape in shapes:
            rings = [shape.exterior] + list(shape.interiors)
            self.assertTrue(all(
                abs(x1 - x0) < 1e-9 or abs(y1 - y0) < 1e-9
                for ring in rings
                for (x0, y0), (x1, y1) in zip(
                    ring.coords, list(ring.coords)[1:])))

    def test_declared_internal_power_plane_is_not_a_reserved_pour(self):
        board = pcbnew.BOARD()
        board.SetCopperLayerCount(6)
        props = board.GetProperties()
        props["CEC_FAB_PROFILE"] = "jlcpcb_6l_pofv_signal"
        board.SetProperties(props)
        board.SetLayerName(board.GetLayerID("In3.Cu"), "PWR")
        power = pcbnew.NETINFO_ITEM(board, "PWR")
        signal = pcbnew.NETINFO_ITEM(board, "SIG")
        board.Add(power)
        board.Add(signal)
        zone = pcbnew.ZONE(board)
        zone.SetNet(power)
        zone.SetLayer(board.GetLayerID("In3.Cu"))
        outline = zone.Outline()
        outline.NewOutline()
        for x, y in ((0, 0), (10, 0), (10, 10), (0, 10)):
            outline.Append(pcbnew.VECTOR2I_MM(x, y))
        board.Add(zone)
        via = pcbnew.PCB_VIA(board)
        via.SetNet(signal)
        via.SetPosition(pcbnew.VECTOR2I_MM(5, 5))
        via.SetWidth(pcbnew.FromMM(0.6))
        via.SetDrill(pcbnew.FromMM(0.3))
        via.SetLayerPair(pcbnew.F_Cu, pcbnew.B_Cu)
        board.Add(via)
        self.assertEqual(FAB.board_profile_name(board), "jlcpcb_6l_pofv_signal")
        report = C.laid_pour_incursion_summary(board)
        self.assertFalse(report["applicable"])
        self.assertEqual(report["status"], "na")


class TestRealHubAllocation(unittest.TestCase):
    HUB = os.path.join(ROOT, "beta", "hub-standard-rev2", "candidate",
                       "hub-standard-rev2-candidate.kicad_pcb")

    @unittest.skipUnless(os.path.isfile(HUB), "Hub candidate required")
    def test_absent_requested_rail_is_refused(self):
        board = pcbnew.LoadBoard(self.HUB)
        with self.assertRaises(SLAB.SlabAllocationError) as raised:
            SLAB.synthesize_slab_pours(
                board, [{"net": "/NO_SUCH_RAIL", "layers": ("In3.Cu",)}])
        self.assertEqual(raised.exception.failures,
                         (("/NO_SUCH_RAIL", "In3.Cu"),))

    @unittest.skipUnless(os.path.isfile(HUB), "Hub candidate required")
    def test_stale_candidate_diagnostic_reports_every_current_ask(self):
        path = os.path.join(ROOT, "tests", "fixtures", "native-202608",
                            os.path.relpath(self.HUB, ROOT))
        board = pcbnew.LoadBoard(path)
        asks = WAVE.BOARD_PARAMS["hub-standard-rev2"]["pour_asks"]
        previous = os.environ.get("CEC_THERMAL_BOARD_HINT")
        os.environ["CEC_THERMAL_BOARD_HINT"] = path
        try:
            pours, report = SLAB.synthesize_slab_pours(
                board, asks, strict=False)
        finally:
            if previous is None:
                os.environ.pop("CEC_THERMAL_BOARD_HINT", None)
            else:
                os.environ["CEC_THERMAL_BOARD_HINT"] = previous
        expected = {(ask["net"], "In3.Cu") for ask in asks}
        self.assertEqual(set(report), expected)
        failures = {key for key, row in report.items()
                    if row.get("allocation_failed_closed")}
        self.assertTrue(failures)
        self.assertLess(failures, expected)
        # Non-strict is diagnostic only: it may return provisional polygons,
        # including zero or multiple fragments for an ask. Failed rows remain
        # explicitly blocked and cannot be released; a rail that now satisfies
        # the invariant may report success. Do not encode the retired
        # one-giant-manifold-per-rail shape as an allocation contract.
        self.assertTrue(pours)
        self.assertLessEqual({p["net"] for p in pours},
                             {ask["net"] for ask in asks})

    @unittest.skipUnless(os.path.isfile(HUB), "Hub candidate required")
    def test_current_hub_allocation_refuses_each_unsatisfied_width(self):
        board = pcbnew.LoadBoard(self.HUB)
        asks = WAVE.BOARD_PARAMS["hub-standard-rev2"]["pour_asks"]
        previous = os.environ.get("CEC_THERMAL_BOARD_HINT")
        os.environ["CEC_THERMAL_BOARD_HINT"] = self.HUB
        try:
            with self.assertRaises(SLAB.SlabAllocationError) as raised:
                SLAB.synthesize_slab_pours(
                    board, asks)
        finally:
            if previous is None:
                os.environ.pop("CEC_THERMAL_BOARD_HINT", None)
            else:
                os.environ["CEC_THERMAL_BOARD_HINT"] = previous
        diagnostic_board = pcbnew.LoadBoard(self.HUB)
        previous = os.environ.get("CEC_THERMAL_BOARD_HINT")
        os.environ["CEC_THERMAL_BOARD_HINT"] = self.HUB
        try:
            _pours, report = SLAB.synthesize_slab_pours(
                diagnostic_board, asks, strict=False)
        finally:
            if previous is None:
                os.environ.pop("CEC_THERMAL_BOARD_HINT", None)
            else:
                os.environ["CEC_THERMAL_BOARD_HINT"] = previous
        expected_failures = {key for key, row in report.items()
                             if row.get("allocation_failed_closed")}
        self.assertEqual(set(raised.exception.failures), expected_failures)


if __name__ == "__main__":
    unittest.main()
