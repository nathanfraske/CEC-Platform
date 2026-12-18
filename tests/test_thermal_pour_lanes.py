"""Geometry and signed section controls independent of product boards."""

import json
from pathlib import Path

import numpy as np
import pytest
import shapely as sh
from shapely.affinity import rotate

from cec_toolkit import pour_lanes as lanes
from cec_toolkit import pour_flow as flow
from cec_toolkit.paths import sha


def sites(poly, obstacles=None):
    return lanes._measure(poly, "RAIL", "FOIL", 0, poly, lambda: obstacles or (sh.STRtree([]), []))


def hourglass():
    return sh.union_all([sh.box(0, 0, 4, 4), sh.box(4, 1.75, 4.25, 2.25), sh.box(4.25, 0, 8.25, 4)])


@pytest.mark.parametrize("angle", [0, 90, 37])
def test_automatic_throat_is_a_local_cut_not_an_ampacity_claim(angle):
    geometry = rotate(hourglass(), angle, origin=(4.125, 2))
    cuts = sites(geometry)
    narrow = min((q for q in cuts if q["separates_component"]), key=lambda q: q["width_mm"])
    assert narrow["width_mm"] == pytest.approx(0.5, abs=1e-6)
    assert narrow["smaller_side_mm2"] > 15 and narrow["contraction"] > 1.3
    assert not sites(sh.box(0, 0, 8, 2))
    assert lanes.advisories(cuts)
    assert "ampacity" not in narrow


def test_hole_arm_and_wider_parallel_path_are_distinct():
    p = sh.box(0, 0, 12, 8).difference(sh.Point(6, 1.7).buffer(1.2, quad_segs=32))
    front = min(sites(p), key=lambda r: r["width_mm"])
    assert front["width_mm"] == pytest.approx(0.50)
    assert not front["separates_component"]
    assert not lanes.advisories([front])

    def through_both(parts):
        return any(
            piece.covers(sh.Point(2, 4)) and piece.covers(sh.Point(10, 4)) for piece in parts
        )

    measured = lanes.estimate_width([p], [0], through_both)
    assert measured["upper_mm"] - measured["lower_mm"] <= 0.001
    assert measured["lower_mm"] > 3.9


def test_obstacle_bank_cuts_a_lane_without_an_open():
    # Same saved island surrounds the joined antipads. Projection through
    # the center sees an opening of 0.16 mm on the short way through.
    aperture = sh.union_all(
        [sh.Point(x, 0).buffer(0.9) for x in (-1.0, 1.0)] + [sh.box(-1, -0.08, 1, 0.08)]
    )
    p = sh.box(-5, -5, 5, 5).difference(aperture)
    features = [(-0.85, 0, "via"), (-0.85, 0.32, "via"), (0.9, 0, "pad")]
    shapes = [sh.Point(x, y).buffer(0.3) for x, y, _ in features]
    obj = [
        dict(net="FOREIGN", at_mm=[x, y], kind=k, uuid=str(i))
        for i, (x, y, k) in enumerate(features)
    ]
    gap = next(
        row
        for row in sites(p, (sh.STRtree(shapes), obj))
        if row["type"] == "pour_lane_interruption"
    )
    assert gap["gap_mm"] == pytest.approx(0.16)
    assert gap["global_continuity"] and set(gap["native_uuids"]) == {"0", "1", "2"}
    assert not [
        q for q in sites(p, (sh.STRtree(shapes[:2]), obj)) if q["type"] == "pour_lane_interruption"
    ]
    assert not [q for q in sites(p) if q["type"] == "pour_lane_interruption"]


def _field(kind="pour_throat"):
    site = dict(
        at_mm=[1, 0.4], section_axis="x", type=kind, net="RAIL", layer="FOIL", zone_uuids=["z"]
    )
    if kind == "pour_lane_interruption":
        site.update(
            gap_mm=0.16,
            obstruction_candidates=[
                dict(kind="pad", at_mm=[1, 1]),
                dict(kind="via", at_mm=[0.3, 1]),
            ],
        )
    else:
        site["width_mm"] = 0.5
    return dict(
        fields=[dict(net="RAIL", layer="FOIL", selected_sites=[site])],
        native_layer_names={"F.Cu": "FOIL"},
    )


def _table(cold):
    def face(y, current):
        return [1, y, 1, current, 0.002 * current**2, 0.2, abs(current) / (0.2 * 0.035)]

    return np.array(
        [face(0.1, 0.3), face(0.3, 0.3), face(0.5, 0.3)]
        + [face(1.1 + 0.2 * i, current) for i, current in enumerate(cold)]
    )


def test_signed_section_separates_counterflow_and_quiet_arm():
    def scan(flow_values):
        return flow.measure(
            "RAIL",
            {"FOIL": _table(flow_values)},
            0.2,
            (0, 0),
            1.0,
            _field("pour_lane_interruption"),
        )

    quiet = scan([0.001, -0.001, 0, 0, 0, 0])
    assert {r["type"] for r in quiet["advisories"]} == {
        "low_branch_utilization",
        "sheet_current_concentration",
    }
    upper, lower = quiet["sections"][0]["arms"]
    assert lower["absolute_A"] == pytest.approx(0.002) and lower["signed_A"] == 0
    assert upper["signed_A"] == pytest.approx(0.9)
    busy = scan([0.25, -0.25, 0.25, -0.25, 0, 0])
    assert busy["sections"][0]["arms"][1]["counterflow"]
    assert not any(r["type"] == "low_branch_utilization" for r in busy["advisories"])
    absent = flow.measure("RAIL", {}, 0.2, (0, 0), 1.0, _field())
    assert absent["status"] == "unassessed" and not absent["advisories"]


def test_capture_requires_complete_links_and_discards_failed_last_iteration():
    from types import SimpleNamespace

    collector = flow.Capture(_field())
    grid = SimpleNamespace(grid_mm=0.2, xmin=0.0, ymin=0.0)
    sol = dict(nodes=[(0, 1), (0, 0)], links=[(0, 1, 0.2, 0)], V=[0.1, 0])
    records = [
        dict(
            kind="sheet",
            layer="F.Cu",
            orientation="x",
            x_mm=1,
            y_mm=0.5,
            current_A=0.5,
            joule_W=0.05,
            effective_width_mm=0.2,
            J_A_per_mm2=71.42857143,
        )
    ]
    collector("RAIL", grid, 1.0, records, sol)
    row = dict(pitch_mm=0.2, usable=True, currents_A={"RAIL": 1.0})
    mesh = {"runs": [row]}
    collector.attach(mesh)
    assert row["sheet_status"] == "diagnostic"
    assert row["sheet_observations"][0]["sections"][0]["arms"][0]["signed_A"] == -0.5
    # Never fall back to the previous successful outer iteration.
    collector("RAIL", grid, 1.0, [], sol)
    collector.attach(mesh)
    assert row["sheet_status"] == "unassessed"
    row["usable"] = False
    collector.attach(mesh)
    assert row["sheet_observations"] == []


def test_numeric_import_rejects_identity_and_grid_errors(tmp_path, monkeypatch):
    import cec_thermal2d
    from types import SimpleNamespace

    board = SimpleNamespace(
        GetEnabledLayers=lambda: SimpleNamespace(CuStack=lambda: [0]),
        GetLayerName=lambda layer: "FOIL",
    )
    monkeypatch.setattr(cec_thermal2d, "_board_geometry", lambda board: (0, 0, 4, 4))
    manifest = tmp_path / "manifest.json"
    path = tmp_path / "slice.npy"
    values = _table([0.001, -0.001, 0, 0, 0, 0])
    raw = np.column_stack((np.zeros(len(values)), values))
    np.save(path, raw)
    row = dict(
        mode="cold",
        net="RAIL",
        file=path.name,
        sha256=sha(path),
        pitch_mm=0.2,
        foil_mm=[0.035],
        current_A=1.0,
        scope="diagnostic",
    )
    profile = dict(
        format="cec.pour-sheets.v1", board_sha256="a" * 64, layers=["FOIL"], fields=[row]
    )

    def save():
        manifest.write_text(json.dumps(profile))

    def check():
        return flow.imported(manifest, "a" * 64, board, _field())

    save()
    assert check()[0]["sections"][0]["arms"][1]["signed_A"] == 0
    row["bounds_mm"] = [0, 0, 4, 4]
    save()
    cropped = check()[0]
    assert cropped["issues"][0]["reason"] == "cropped_section" and not cropped["advisories"]
    row["bounds_mm"] = [0, 0, 4, 1]
    save()
    with pytest.raises(ValueError, match="outside_export_bounds"):
        check()
    del row["bounds_mm"]
    save()
    with pytest.raises(ValueError, match="board"):
        flow.imported(manifest, "b" * 64, board, _field())
    row["foil_mm"] = [0.07]
    save()
    with pytest.raises(ValueError, match="density"):
        check()
    row["foil_mm"] = [0.035]
    np.save(path, np.vstack([raw, raw[0]]))
    save()
    with pytest.raises(ValueError, match="digest"):
        check()
    row["sha256"] = sha(path)
    save()
    with pytest.raises(ValueError, match="duplicate"):
        check()
    for col, value in [(0, 1.0), (1, 1.002), (3, 0.5), (4, np.nan), (5, -1.0), (6, 0.21)]:
        bad = raw.copy()
        bad[0, col] = value
        np.save(path, bad)
        row["sha256"] = sha(path)
        save()
        with pytest.raises(ValueError):
            check()


def test_real_board_thermal_automatically_observes_complete_signed_links(tmp_path):
    pytest.importorskip("pcbnew")
    from cec_toolkit.thermal import screen

    folder = Path(__file__).resolve().parents[1] / "tests/fixtures/pcb-review/solid"
    modes = json.loads((folder / "pcb-review-profile.json").read_bytes())["thermal_modes"]
    receipt = screen(folder / "coupon.kicad_pcb", modes, tmp_path)
    result = json.loads(Path(receipt["report"]).read_bytes())["modes"][0]
    assert result["verdict"] == "PASS"
    assert receipt["sheet_status"][result["id"]] == "diagnostic"
    assert result["sheet_pitch_mm"] == result["mesh"]["runs"][-1]["pitch_mm"]
    for r in result["mesh"]["runs"]:
        assert r["sheet_status"] == "diagnostic"
        assert r["sheet_observations"][0]["peaks"][0]["peak_A_mm2"] > 0
        assert not r["sheet_observations"][0]["advisories"]


def test_receive_automatically_finds_saved_neck_and_queues_signed_observations(tmp_path):
    import shutil

    pytest.importorskip("pcbnew")
    from cec_toolkit.runtime import invoke

    source = Path(__file__).resolve().parents[1] / "tests/fixtures/pcb-review/solid"
    project = tmp_path / "coupon"
    shutil.copytree(source, project)
    path = project / "coupon.kicad_pcb"
    # A disposable test coupon. Let the regular private refill generate
    # the actual saved metal instead of treating the outline as copper.
    old = "(xy 1 2) (xy 19 2) (xy 19 10) (xy 1 10)"
    shape = "(xy 1 2) (xy 9.75 2) (xy 9.75 5.5) (xy 10.25 5.5) (xy 10.25 2) (xy 19 2) (xy 19 10) (xy 10.25 10) (xy 10.25 6.5) (xy 9.75 6.5) (xy 9.75 10) (xy 1 10)"
    assert path.read_text().count(old) == 1
    path.write_text(path.read_text().replace(old, shape))
    p = project / "pour-fill-profile.json"
    spec = json.loads(p.read_bytes())
    spec["connections"][0].pop("min_neck_mm")
    p.write_text(json.dumps(spec))
    before = sha(path)
    begin = invoke("bulk_begin", dict(board=str(path), intent="Observe bus"), tmp_path)
    result = invoke(
        "bulk_receive", dict(session=begin["session"], revision=begin["revision"]), tmp_path
    )
    assert result["ok"] and sha(path) == before
    report = json.loads(Path(result["pour_fill"]["report"]).read_bytes())
    measured = report["connections"][0]["disk_path_width"]
    assert measured["lower_mm"] == pytest.approx(1.0, abs=0.002)
    assert measured["upper_mm"] - measured["lower_mm"] <= 0.001
    assert report["within_declared_intent"] and report["summary"]["connections_failed"] == 0
    queue = json.loads(Path(result["repair_queue"]["report"]).read_bytes())
    alerts = {r["rule"]: r for r in queue["rows"] if r.get("advisory_only")}
    assert "pour_throat" in alerts
    assert alerts["pour_throat"]["xy_mm"] == pytest.approx([10.0, 6.0], abs=0.15)
    assert "sheet_current_concentration" in alerts
    assert alerts["sheet_current_concentration"]["evidence"]["arm"]["signed_A"] == pytest.approx(
        2.0, abs=0.01
    )
    assert queue["scope"]["sheet_current"] == "diagnostic"
    assert not queue["release_authority"]
    plan = json.loads(Path(result["repair_plan"]["report"]).read_bytes())
    assert any(a["advisory_only"] and "A/mm²" in a["detail"] for a in plan["actions"])


def test_lane_observations_do_not_count_as_trial_improvements_or_regressions():
    from cec_toolkit.review import _trial_counts

    queue = dict(rows=[dict(id="required")], inventory=[dict(id="inventory")])
    previous, _ = _trial_counts(queue)
    queue["rows"].append(dict(id="local", advisory_only=True))
    current, advisory = _trial_counts(queue)
    assert previous == current == {"required": 1, "inventory": 1}
    assert advisory == {"local": 1}


def test_same_net_other_island_is_not_a_parallel_arm():
    geometry = _field()
    geometry["fields"][0]["selected_sites"][0]["same_component_intervals_mm"] = [[0.0, 0.6]]
    scan = flow.measure("RAIL", {"FOIL": _table([0.001] * 6)}, 0.2, (0, 0), 1.0, geometry)
    assert not scan["advisories"]
    assert len(scan["sections"][0]["arms"]) == 1


def test_budget_does_not_disappear_or_claim_a_clear_field(monkeypatch, tmp_path):
    monkeypatch.setattr(lanes, "MAX_SITES", 2)
    from types import SimpleNamespace

    board = SimpleNamespace(GetEnabledLayers=lambda: SimpleNamespace(CuStack=lambda: []))
    fields = {("F.Cu", "SENSE"): ({"status": "measured"}, [hourglass()])}
    (tmp_path / "pcb-intent.json").write_text(
        json.dumps(
            {"connections": {"monitor": {"role": "kelvin", "net": "SENSE", "force": ["J1.1"]}}}
        )
    )
    report = lanes.survey(board, None, tmp_path / "sample.kicad_pcb", fields)
    assert report["coverage"] == "partial" and not report["advisories"]
    row = report["fields"][0]
    assert row["roles"] == ["force", "kelvin"] and row["status"] == "unassessed"
    assert row["issues"][0]["reason"] == "component_site_limit"
