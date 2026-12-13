"""Saved fill is not the authored polygon or the routed same-net network."""

import hashlib
import json
from pathlib import Path

import pytest

from cec_toolkit.pour_fill import audit_pour_fill
from cec_toolkit.runtime import invoke


@pytest.fixture
def maker(tmp_path):
    pytest.importorskip("shapely", minversion="2.0")
    k = pytest.importorskip("pcbnew")

    def make(*, barrier=False, hole=False, fill=True, overlap=False, back_only=False):
        b = k.BOARD()
        nets = {}
        for name in ("VCC", "GND"):
            nets[name] = k.NETINFO_ITEM(b, name)
            b.Add(nets[name])

        def xy(x, y):
            return k.VECTOR2I(k.FromMM(x), k.FromMM(y))

        edge = k.PCB_SHAPE(b)
        edge.SetShape(k.SHAPE_T_RECT)
        edge.SetStart(xy(0, 0))
        edge.SetEnd(xy(20, 15))
        edge.SetLayer(k.Edge_Cuts)
        b.Add(edge)

        def rectangle(poly, bounds, hole_index=-1):
            x0, y0, x1, y1 = bounds
            for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
                poly.Append(k.FromMM(x), k.FromMM(y), 0, hole_index)

        def zone(bounds, layer=k.F_Cu, cutout=None):
            z = k.ZONE(b)
            z.SetNet(nets["VCC"])
            z.SetLayer(layer)
            z.SetLocalClearance(k.FromMM(.2))
            z.SetMinThickness(k.FromMM(.1))
            z.SetPadConnection(k.ZONE_CONNECTION_FULL)
            z.SetIslandRemovalMode(k.ISLAND_REMOVAL_MODE_NEVER)
            poly = z.Outline()
            poly.NewOutline()
            rectangle(poly, bounds)
            if cutout:
                rectangle(poly, cutout, poly.NewHole(0))
            b.Add(z)

        if back_only:
            zone((1, 1, 5, 8))
            zone((5, 1, 10, 8), k.B_Cu)
        else:
            zone((1, 1, 10, 8), cutout=(4, 3, 6, 5) if hole else None)
            if overlap:
                zone((8, 1, 12, 8))
        vias = {}

        def via(x, y, net, width=.6, drill=.3):
            v = k.PCB_VIA(b)
            v.SetPosition(xy(x, y))
            v.SetLayerPair(k.F_Cu, k.B_Cu)
            v.SetWidth(k.FromMM(width))
            v.SetDrill(k.FromMM(drill))
            v.SetNet(nets[net])
            b.Add(v)
            return v

        if barrier:
            # A foreign-via clearance wall divides the actual fill. A back
            # trace and two power vias still connect the electrical network.
            for i in range(10):
                via(5.5, .9 + i * .8, "GND", .9, .4)
            for name, x in (("source", 2), ("sink", 9)):
                vias[name] = via(x, 4, "VCC").m_Uuid.AsString()
            path = ((2, 4), (2, 10), (9, 10), (9, 4))
            for a, c in zip(path, path[1:]):
                track = k.PCB_TRACK(b)
                track.SetLayer(k.B_Cu)
                track.SetStart(xy(*a))
                track.SetEnd(xy(*c))
                track.SetWidth(k.FromMM(.3))
                track.SetNet(nets["VCC"])
                b.Add(track)
        b.BuildConnectivity()
        if fill:
            filler = k.ZONE_FILLER(b)
            filler.Fill(b.Zones())
        p = tmp_path / ("filled" if fill else "unfilled")
        p.mkdir(exist_ok=True)
        path = p / "power.kicad_pcb"
        assert k.SaveBoard(str(path), b)
        return path, vias

    return make


def profile(source=(2, 4), sink=(9, 4), **extra):
    return dict(format="cec.pour-fill.v1", connections=[dict(
        id="power", net="VCC", layer="F.Cu", source=dict(point_mm=source),
        sink=dict(point_mm=sink), **extra)])


def test_via_wall_is_split_even_when_back_trace_connects_it(maker):
    path, vias = maker(barrier=True)
    request = profile()
    row = request["connections"][0]
    row["source"] = dict(uuid=vias["source"])
    row["sink"] = dict(uuid=vias["sink"])
    report = audit_pour_fill(path, ["F.Cu"], request)
    field = report["fields"][0]
    assert report["complete"]
    assert field["significant_component_count"] == 2
    assert 0 < field["fill_fraction"] < .95
    assert field["authored_area_mm2"] == pytest.approx(63)
    assert not report["connections"][0]["continuous"]
    assert report["connections"][0]["probe"]["breaks"] >= 1
    assert report["summary"]["connections_failed"] == 1
    assert not report["within_declared_intent"]


def test_void_on_straight_probe_is_not_false_disconnection(maker):
    path, _ = maker(hole=True)
    report = audit_pour_fill(path, ["F.Cu"], profile())
    assert report["connections"][0]["continuous"]
    assert report["connections"][0]["probe"]["breaks"] == 1
    assert report["connections"][0]["probe"]["filled_sections"] == 2
    assert report["fields"][0]["authored_area_mm2"] == pytest.approx(59)
    around = profile(path_mm=[[2, 4], [2, 2], [9, 2], [9, 4]])
    check = audit_pour_fill(path, ["F.Cu"], around)["connections"][0]
    assert check["probe"]["breaks"] == 0
    assert check["probe"]["kind"] == "specified_path"


def test_overlapping_outlines_are_not_double_counted(maker):
    path, _ = maker(overlap=True)
    field = audit_pour_fill(path, ["F.Cu"])["fields"][0]
    assert field["zone_count"] == 2
    assert field["authored_area_mm2"] == pytest.approx(77)
    assert field["significant_component_count"] == 1
    assert field["filled_area_mm2"] <= 77.000001


def test_unfilled_copper_is_unverified_not_a_contour_pass(maker):
    path, _ = maker(fill=False)
    report = audit_pour_fill(path, ["F.Cu"], profile())
    assert not report["complete"]
    assert report["fields"][0]["filled_area_mm2"] is None
    assert report["connections"][0]["continuous"] is None
    assert not report["within_declared_intent"]


def test_no_layer_projection_or_cross_layer_bridge(maker):
    path, _ = maker(back_only=True)
    report = audit_pour_fill(path, ["F.Cu", "B.Cu"], profile())
    assert not report["connections"][0]["continuous"]
    assert all(row["significant_component_count"] == 1 for row in report["fields"])


def test_profile_bounds_pin_and_read_only_public_tool(maker, tmp_path):
    path, _ = maker()
    before = path.read_bytes()
    request = profile(min_fill_fraction=1)
    request["board_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="SHA"):
        audit_pour_fill(path, profile=request)
    request["board_sha256"] = hashlib.sha256(before).hexdigest()
    file = tmp_path / "pour.json"
    file.write_text(json.dumps(request))
    result = invoke("pour_fill_audit", dict(board=str(path), layers=["F.Cu"], profile=str(file)), tmp_path)
    assert result["ok"] and result["summary"]["connections_continuous"] == 1
    assert path.read_bytes() == before
    assert not result["release_authority"]


def test_fill_fraction_requirement_is_not_replaced_by_point_connection(maker):
    path, _ = maker(barrier=True)
    request = profile(source=(2, 3), sink=(3, 3), min_fill_fraction=.99)
    report = audit_pour_fill(path, ["F.Cu"], request)
    assert report["connections"][0]["continuous"]
    assert not report["connections"][0]["meets_requested_fill_fraction"]
    assert report["summary"]["connections_failed"] == 1
    assert not report["within_declared_intent"]


def test_invalid_authored_contour_is_not_silently_repaired(maker):
    k = pytest.importorskip("pcbnew")
    path, _ = maker()
    b = k.LoadBoard(str(path))
    z = next(iter(b.Zones()))
    outline = z.Outline()
    outline.RemoveAllContours()
    outline.NewOutline()
    for x, y in ((1, 1), (10, 8), (1, 8), (10, 1)):
        outline.Append(k.FromMM(x), k.FromMM(y))
    assert k.SaveBoard(str(path), b)
    report = audit_pour_fill(path, ["F.Cu"], profile())
    assert not report["complete"]
    assert report["fields"][0]["status"] == "unverified_geometry"
    assert report["connections"][0]["continuous"] is None


def test_fab_margins_exposes_the_same_pour_measurement(maker, tmp_path):
    path, _ = maker()
    file = tmp_path / "pour.json"
    file.write_text(json.dumps(profile()))
    result = invoke("fab_margins", dict(board=str(path), pour_layers=["F.Cu"],
                                       pour_profile=str(file)), tmp_path)
    assert result["ok"], result
    report = json.loads(Path(result["checks"]["pour_fill"]["report"]).read_text())
    assert report["summary"]["connections_continuous"] == 1
    assert report["board_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()


def test_profile_is_captured_and_receive_always_measures_fill(maker, tmp_path):
    path, _ = maker(barrier=True)
    (path.parent / "pour-fill-profile.json").write_text(json.dumps(profile()))
    started = invoke("bulk_begin", dict(board=str(path), intent="Check saved power geometry"), tmp_path)
    assert started["ok"], started
    checked = invoke("bulk_receive", dict(session=started["session"], revision=started["revision"]), tmp_path)
    assert checked["ok"], checked
    result = checked["pour_fill"]
    assert result["complete"] and result["summary"]["connections_failed"] == 1
    assert any("pour coverage" in item for item in checked["outstanding_checks"])
    assert (json.loads(Path(result["report"]).read_text())["board_sha256"]
            == checked["checked_board_sha256"])


def test_minimum_neck_is_separate_from_continuity(maker):
    path, _ = maker(hole=True)
    assert audit_pour_fill(path, profile=profile(min_neck_mm=.5))["within_declared_intent"]
    strict = audit_pour_fill(path, profile=profile(source=(3, 6), sink=(8, 6), min_neck_mm=3.1))
    assert strict["connections"][0]["continuous"]
    assert not strict["connections"][0]["meets_neck_screen"]
    assert not strict["within_declared_intent"]
    assert audit_pour_fill(path)["endpoint_coverage"] == "unassessed"


def test_one_invalid_saved_ring_blocks_only_its_field_and_dependent_solve(maker, tmp_path):
    import pcbnew as k
    from cec_filled_geometry import InvalidNativeFill
    from cec_thermal_faces import conductors

    path, _ = maker(back_only=True)
    board = k.LoadBoard(str(path))
    zone = next(z for z in board.Zones() if z.IsOnLayer(k.B_Cu))
    copper = k.SHAPE_POLY_SET()
    copper.NewOutline()
    for x, y in [(5, 1), (9, 1), (9, 5), (7, 5), (8, 4), (7, 3), (7, 5), (5, 5)]:
        copper.Append(k.FromMM(x), k.FromMM(y), 0, -1)
    zone.SetFilledPolysList(k.B_Cu, copper)
    zone.SetIsFilled(True)
    zone.SetNeedRefill(False)
    with pytest.raises(InvalidNativeFill) as exc:
        conductors(board, {k.B_Cu: "B.Cu"}, {"VCC"}, True, lambda: None)
    assert exc.value.finding["zone_uuids"] == [zone.m_Uuid.AsString()]
    assert exc.value.finding["at_mm"] == [7, 5]
    assert k.SaveBoard(str(path), board)
    original = hashlib.sha256(path.read_bytes()).hexdigest()
    result = invoke("fab_margins", dict(board=str(path), pour_layers=["F.Cu", "B.Cu"]), tmp_path)
    assert result["ok"] and not result["complete"] and result["checks"]["drill_margin"]["complete"]
    assert set(result["incomplete_checks"]) == {"pour_copper", "pour_fill"}
    reports = {
        name: json.loads(Path(row["report"]).read_text()) for name, row in result["checks"].items()
    }
    layers = reports["pour_copper"]["layers"]
    assert layers["F.Cu"]["filled_components"]
    assert not layers["B.Cu"]["filled_components"] and not layers["B.Cu"]["tracks_covered"]
    assert layers["B.Cu"]["unverified_fields"][0]["at_mm"] == [7, 5]
    assert reports["pour_fill"]["summary"]["unverified_fields"] == 1
    assert hashlib.sha256(path.read_bytes()).hexdigest() == original
