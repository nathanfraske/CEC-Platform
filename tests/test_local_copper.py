"""Physical copper fixtures for open shoulders, interrupted fields and duplicate routes."""

# ruff: noqa: E402
import hashlib
import json
from pathlib import Path

import pytest

sh = pytest.importorskip("shapely", minversion="2")
k = pytest.importorskip("pcbnew")
from cec_toolkit.local_copper import audit, landing_gap, roles_for, uid, edge_notches, DEFAULTS
from cec_toolkit.copper_refine import crop_single_lobe, modify
from cec_toolkit.runtime import invoke
from cec_native_items import create_empty_board


def test_open_triangle_distinct_from_antipad_and_clearance():
    envelope = sh.box(0, 0, 3, 2)
    triangle = sh.Polygon([(1, 0), (2, 0), (1.5, 0.6)])
    copper = envelope.difference(triangle)
    found = landing_gap(envelope, copper, [], 0.15, 0.01, 0.1)
    assert len(found) == 1 and found[0][0].area == pytest.approx(0.3)
    assert not landing_gap(envelope, copper, [sh.Point(1.5, 0.2)], 0.15, 0.01, 0.1)
    void = sh.Point(1.5, 1).buffer(0.4)
    assert not landing_gap(envelope, envelope.difference(void), [], 0.15, 0.01, 0.1)
    assert not landing_gap(envelope, envelope, [], 0.15, 0.01, 0.1)


def test_cut_retains_other_contacts():
    boundary = sh.box(0, 0, 5, 2)
    a = sh.box(0, 0, 2, 2)
    b = sh.box(3, 0, 5, 2)
    result = crop_single_lobe(boundary, a, b)
    assert result.covers(b) and not result.intersects(a)
    with pytest.raises(ValueError):
        crop_single_lobe(boundary, a, b.union(sh.box(0.1, 1, 1, 2)))


def test_no_feed_required_for_authored_notch_and_holes_stay_open():
    plate = sh.box(0, 0, 8, 6).difference(sh.box(2, 2, 3, 3))
    assert not list(edge_notches(plate, DEFAULTS))
    wedge = sh.Polygon([(1, 0), (2, 0), (1.5, 0.6)])
    notch, mouth = next(edge_notches(plate.difference(wedge), DEFAULTS))
    assert notch.equals(wedge) and mouth.length == pytest.approx(1)
    assert not list(edge_notches(plate.difference(sh.box(1, -1, 5, 1)), DEFAULTS))


def test_physical_notch_without_feed_and_keepout(tmp_path):
    path, _ = fixture(tmp_path)
    b = k.LoadBoard(str(path))
    z = next(z for z in b.Zones() if z.IsOnLayer(k.F_Cu) and z.GetPosition().x < k.FromMM(6))
    z.Outline().RemoveAllContours()
    z.Outline().NewOutline()
    for x, y in ((4, 3), (5.5, 3), (5.5, 3.5), (5, 4), (5.5, 4.5), (5.5, 5.3), (4, 5.3)):
        z.Outline().Append(k.FromMM(x), k.FromMM(y))

    def findings():
        b.BuildConnectivity()
        k.ZONE_FILLER(b).Fill(b.Zones())
        assert k.SaveBoard(str(path), b)
        return [r for r in audit(path)["observations"] if r["type"] == "open_pour_notch"]

    assert len(findings()) == 1
    guard = k.ZONE(b)
    guard.SetLayer(k.F_Cu)
    guard.SetIsRuleArea(True)
    guard.SetDoNotAllowZoneFills(True)
    guard.Outline().NewOutline()
    for x, y in ((5.3, 3.95), (5.4, 3.95), (5.4, 4.05), (5.3, 4.05)):
        guard.Outline().Append(k.FromMM(x), k.FromMM(y))
    b.Add(guard)
    assert not findings()


def fixture(root, branch=False, role="sense", locked=False, thermal=False, tap_x=4.7):
    b = create_empty_board()
    nodes = {}

    def xy(p):
        return k.VECTOR2I(k.FromMM(p[0]), k.FromMM(p[1]))

    for name in ("Rail", "VREF", "Bus"):
        nodes[name] = k.NETINFO_ITEM(b, name)
        b.Add(nodes[name])
    edge = k.PCB_SHAPE(b)
    edge.SetShape(k.SHAPE_T_RECT)
    edge.SetLayer(k.Edge_Cuts)
    edge.SetStart(xy((0, 0)))
    edge.SetEnd(xy((25, 18)))
    b.Add(edge)

    def line(a, c, n, width=0.20, layer=k.F_Cu):
        t = k.PCB_TRACK(b)
        t.SetLayer(layer)
        t.SetWidth(k.FromMM(width))
        t.SetNet(nodes[n])
        t.SetStart(xy(a))
        t.SetEnd(xy(c))
        b.Add(t)
        return t

    def via(a, n):
        t = k.PCB_VIA(b)
        t.SetPosition(xy(a))
        t.SetLayerPair(k.F_Cu, k.B_Cu)
        t.SetWidth(k.FromMM(0.56))
        t.SetDrill(k.FromMM(0.30))
        t.SetNet(nodes[n])
        b.Add(t)
        return t

    def zone(x0, y0, x1, y1, net="Rail", layer=k.F_Cu):
        z = k.ZONE(b)
        z.SetLayer(layer)
        z.SetNet(nodes[net])
        z.SetMinThickness(k.FromMM(0.1))
        z.SetLocalClearance(k.FromMM(0.17))
        z.SetPadConnection(k.ZONE_CONNECTION_THERMAL if thermal else k.ZONE_CONNECTION_FULL)
        z.SetIslandRemovalMode(k.ISLAND_REMOVAL_MODE_NEVER)
        z.Outline().NewOutline()
        for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
            z.Outline().Append(xy((x, y)))
        b.Add(z)
        return z

    zone(4, 3, 5.4, 5.3)
    via((3, 4), "Rail")
    via((4.25, 3.5), "Rail")
    via((4.55, 4.8), "Rail")
    link = line((3, 4), (4.25, 3.5), "Rail", 0.20)
    via((8.4, 4), "Rail")
    via((11.6, 4), "Rail")
    zone(2, 3, 12, 8, "Rail", k.B_Cu)
    zone(2, 10, 7, 13, "VREF", k.B_Cu)
    line((10, 2), (10, 6), "Bus", 0.20, k.B_Cu)
    via((10, 2), "Bus")
    via((10, 6), "Bus")
    zone(8, 3, 12, 5)
    line((10, 2), (10, 6), "Bus")
    via((8.8, 4.7), "Rail")
    a = (3, 12)
    c = (6, 12)
    via(a, "VREF")
    via(c, "VREF")
    via((tap_x, 12), "VREF")
    line(a, c, "VREF").SetLocked(locked)
    line(a, (4.5, 11.3), "VREF")
    line((4.5, 11.3), c, "VREF")
    if branch:
        line((4.5, 11.3), (4.5, 10.5), "VREF")
        via((4.5, 10.5), "VREF")
    b.BuildConnectivity()
    filler = k.ZONE_FILLER(b)
    filler.Fill(b.Zones())
    path = root / "native.kicad_pcb"
    assert k.SaveBoard(str(path), b)
    path.with_name("pcb-intent.json").write_text(
        json.dumps(
            dict(
                connections={
                    "ref": dict(net="VREF", role=role),
                    "supply": dict(net="Rail", role="power"),
                }
            )
        )
    )
    return path, uid(link)


def test_secondary_arrival_on_the_same_ring(tmp_path):
    path, _ = fixture(tmp_path, tap_x=5.2, role="differential")
    loops = audit(path)["loops"]
    assert any(q["via_recontacts"] for q in loops)
    for q in loops:
        for hit in q["via_recontacts"]:
            assert hit["at_mm"] == pytest.approx([5.2, 12])
            assert hit["secondary_contact_mm2"] > 0
            assert not set(hit["track_uuids"]).intersection(hit["launch_uuids"])


def test_detect_and_rebuild_native(tmp_path):
    path, feed = fixture(tmp_path)
    report = audit(path)
    assert report["complete"]
    (shoulder,) = [x for x in report["observations"] if x.get("trace") == feed]
    (lobe,) = [x for x in report["observations"] if x["type"] == "one_via_pour_lobe"]
    assert lobe["split"]
    (loop,) = report["loops"]
    assert not loop["via_recontacts"]
    assert len(loop["terminals"]) == 3 and loop["ends"]
    actions = [
        dict(
            kind="expand",
            net="Rail",
            layer="F.Cu",
            feed=feed,
            zone=shoulder["zone"],
            roles=["power"],
        ),
        dict(
            kind="trim_lobe",
            net="Rail",
            layer="F.Cu",
            via=lobe["via"],
            zone=lobe["zone"],
            roles=["power"],
        ),
        dict(
            kind="single_span",
            net="VREF",
            layer="F.Cu",
            seed=loop["track_uuids"][0],
            width_mm=0.28,
            roles=["sense"],
        ),
    ]
    plan = dict(board_sha256=report["board_sha256"], actions=actions)
    b = k.LoadBoard(str(path))
    changes = modify(b, k, report, plan, roles_for(path))
    assert len(changes) == 3
    assert len(changes[-1]["retired"]) == 3
    assert len(changes[-1]["anchors"]) == 3
    assert (
        sum(t.GetNetname() == "VREF" and not isinstance(t, k.PCB_VIA) for t in b.GetTracks()) == 1
    )
    assert sum(isinstance(t, k.PCB_VIA) for t in b.GetTracks()) == 11
    assert any(t.GetNetname() == "Bus" for t in b.GetTracks())
    spec = tmp_path / "plan.json"
    spec.write_text(json.dumps(plan))
    result = invoke("copper_refine", dict(board=str(path), plan=str(spec)), tmp_path)
    assert [check["verified"] for check in result["checks"]] == [True, False, True]
    assert result["checks"][1]["remaining_contacts"] == ["B.Cu"]
    assert result["native"]["filled_for_this_check"]
    assert result["native"]["unconnected_items"] == 0
    assert result["candidate_sha256"] != report["board_sha256"]
    assert result["candidate"] != str(path)
    assert json.loads(Path(result["after"]).read_text())["summary"]["planar_loops"] == 0
    # Unlike the 14-layer module, this demonstration has only one layer
    # left on the trimmed via. A clean ratsnest must not override native DRC.
    assert not result["native"]["drc"].get("error")
    assert result["state"] == "private_with_findings", result["native"]
    drc = json.loads((Path(result["report"]).parent / "drc.json").read_text())
    assert any(row["type"] == "via_dangling" for row in drc["violations"])
    assert hashlib.sha256(path.read_bytes()).hexdigest() == report["board_sha256"]


@pytest.mark.parametrize(
    "kwargs", [{"role": "kelvin"}, {"role": "differential"}, {"branch": True}, {"locked": True}]
)
def test_dont_cut_taps_or_locked_or_protected_paths(tmp_path, kwargs):
    path, _ = fixture(tmp_path, **kwargs)
    report = audit(path)
    (loop,) = report["loops"]
    plan = dict(
        board_sha256=report["board_sha256"],
        actions=[
            dict(
                kind="single_span",
                net="VREF",
                layer="F.Cu",
                seed=loop["track_uuids"][0],
                width_mm=0.26,
                roles=loop["roles"],
            )
        ],
    )
    with pytest.raises(ValueError):
        modify(k.LoadBoard(str(path)), k, report, plan, roles_for(path))


def test_actions_require_identity_and_solid_connection(tmp_path):
    path, _ = fixture(tmp_path, thermal=True)
    report = audit(path)
    assert not any(x["type"] == "open_power_shoulder" for x in report["observations"])
    with pytest.raises(ValueError):
        modify(
            k.LoadBoard(str(path)),
            k,
            report,
            dict(board_sha256="f" * 64, actions=[]),
            roles_for(path),
        )
    with pytest.raises(ValueError):
        audit(path, policy=dict(depth_mm=0))
    with pytest.raises(ValueError):
        audit(path, layers=["F.Cu", "F.Cu"])


def test_cli_audit_without_explicit_plan_is_read_only(tmp_path):
    path, _ = fixture(tmp_path)
    old = path.read_bytes()
    result = invoke("copper_refine", dict(board=str(path), layers=["F.Cu"]), tmp_path)
    assert result["complete"] and not result["release_authority"]
    assert result["state"] == "review" and "candidate" not in result
    assert json.loads(Path(result["report"]).read_text())["summary"]["planar_loops"] == 1
    assert path.read_bytes() == old
