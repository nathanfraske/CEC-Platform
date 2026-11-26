"""Native geometry, protected timing and ordered multi-lane copper transactions."""

import importlib.util
import json
from pathlib import Path
import sys

import numpy as np
import pcbnew as pcb
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from cec_bus_geometry import channel_map, geometry, native_runs, validate_guides  # noqa: E402
from cec_bus_spine import SpineEnvironment, biarc, propose, write_spines  # noqa: E402
from cec_bus_timing import analyze  # noqa: E402

EX = ROOT / "docs/examples/bus-timing"
spec = importlib.util.spec_from_file_location("striped_board", EX / "make_board.py")
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)


def config(name):
    return json.loads((EX / name).read_text())


@pytest.fixture
def layout(tmp_path):
    board = tmp_path / "fixture.kicad_pcb"
    builder.write(board, True)
    profile, sections, recipe = (
        config(k) for k in ("adc-profile.json", "adc-sections.json", "adc-guides.json")
    )
    result, native, traces = analyze(board, profile, sections)
    return board, profile, sections, recipe, result, native, traces


def test_complete_ordered_four_lane_native_transaction(layout, tmp_path):
    board, p, sections, cfg, before, native, traces = layout
    cfg["source_sha256"] = native.tag
    validate_guides(cfg, p, native)
    old = geometry(p, before, native, traces, cfg)
    assert old["guides"][0]["all_lanes_aligned_and_spaced"]["longest_mm"] == 0
    recipe = tmp_path / "recipe.json"
    recipe.write_text(json.dumps(cfg))
    dest = tmp_path / "accepted"
    write_spines(board, p, sections, recipe, dest, before, native, traces)
    after = json.loads((dest / "after-geometry.json").read_text())
    span = after["guides"][0]
    assert span["all_lanes_aligned_and_spaced"]["longest_mm"] == pytest.approx(7)
    assert [s["min_cross_section_edge_gap_mm"] for s in span["adjacent"]] == pytest.approx(
        [0.85] * 3, abs=1.0e-5
    )
    assert after["groups"]["sample-data"]["foil_changes"] == 0
    patch = json.loads((dest / "copper-patch.json").read_text())["nets"]
    assert set(patch) == {"A", "B", "C", "D"}
    assert all(any(t["type"] == "arc" for t in k["add"]) for k in patch.values())
    after_timing = json.loads((dest / "after-timing.json").read_text())
    assert after_timing["all_paths_measured"]
    assert all(
        b["status"] != "within" or a["status"] == "within"
        for a, b in zip(after_timing["comparisons"], before["comparisons"])
    )
    receipt = json.loads((dest / "spine.json").read_text())
    assert receipt["native_drc"] is None
    assert all(
        g["conservative_minimum_mm"] >= 0.45
        for g in receipt["bundles"][0]["minimum_transition_edge_gaps_mm"]
    )
    cfg["source_sha256"] = "bad"
    with pytest.raises(ValueError, match="different native"):
        validate_guides(cfg, p, native)


def test_reference_clearance_other_copper_and_reference_channel_are_protected(layout):
    board, p, _, cfg, before, b, traces = layout
    g = cfg["guides"][0]
    idx = channel_map(p)
    paths = {n: native_runs(b, traces, *x) for n, x in idx.items()}
    env = SpineEnvironment(b, board)
    with pytest.raises(ValueError, match="insufficient filled"):
        propose(env, p, before, paths, dict(g, reference_net="missing"))
    with pytest.raises(ValueError, match="adjacent"):
        propose(env, p, before, paths, dict(g, reference_layers=["B.Cu"]))
    with pytest.raises(ValueError, match="single-ended data"):
        propose(env, p, before, paths, dict(g, order=["SAMPLE", "A"]))
    k = b.board
    hazard = pcb.PCB_TRACK(k)
    hazard.SetStart(builder.xy(12, 7.4))
    hazard.SetEnd(builder.xy(12, 7.825))
    hazard.SetWidth(pcb.FromMM(0.2))
    hazard.SetLayer(pcb.F_Cu)
    hazard.SetNet(k.FindNet("SAMPLE"))
    k.Add(hazard)
    with pytest.raises(ValueError, match="blocked"):
        propose(SpineEnvironment(b, board), p, before, paths, g)


def test_foil_sequences_include_real_barrel_and_invalid_orders(tmp_path):
    board = tmp_path / "other.kicad_pcb"
    builder.write(board)
    p, s, g = (config(k) for k in ("adc-profile.json", "adc-sections.json", "adc-guides.json"))
    before, n, traces = analyze(board, p, s)
    result = geometry(p, before, n, traces, {"guides": []})
    assert result["legs"]["C"]["foil_sequence"] == ["F.Cu", "In2.Cu", "F.Cu"]
    assert result["legs"]["C"]["copper_mm_by_foil"] == pytest.approx({"F.Cu": 6, "In2.Cu": 13})
    assert result["legs"]["C"]["traversed_vias"] == 2
    assert result["legs"]["C"]["primary_foil"] == "In2.Cu"
    assert result["groups"]["sample-data"]["foil_changes"] == 2
    g["guides"][0]["order"] = ["A", "A"]
    with pytest.raises(ValueError, match="distinct physical"):
        validate_guides(g, p, n)


def test_tangent_biarc_rejects_reversal_and_undersized_radius():
    a = np.array([0.0, 0.0])
    z = np.array([2.0, 0.4])
    u = np.array([1.0, 0.0])
    arcs = biarc(a, u, z, u, 0.1)
    assert [q[0] for q in arcs] == ["arc", "arc"]
    assert arcs[0][1][-1] == pytest.approx(arcs[1][1][0])
    with pytest.raises(ValueError, match="bend limits"):
        biarc(a, u, z, u, 30)
    with pytest.raises(ValueError, match="double back"):
        biarc(a, -u, z, u, 0.1)


def test_wrong_project_or_failed_drc_keeps_diagnostics_without_publishing(
    layout, tmp_path, monkeypatch
):
    board, p, s, cfg, before, b, traces = layout
    with pytest.raises(ValueError, match="rules_sha256"):
        validate_guides(dict(cfg, rules_sha256="incorrect"), p, b)
    recipe = tmp_path / "guide.json"
    recipe.write_text(json.dumps(cfg))

    def rejected(source, stage, out):
        (stage / "drc.json").write_text(
            json.dumps(
                {
                    "violations": [{"type": "clearance"}],
                    "unconnected_items": [],
                    "schematic_parity": [],
                }
            )
        )
        return dict(violations=1, unconnected_items=0, schematic_parity=0)

    monkeypatch.setattr("cec_bus_verification.drc_in_stage", rejected)
    dest = tmp_path / "selection"
    with pytest.raises(ValueError, match="Native DRC rejected"):
        write_spines(board, p, s, recipe, dest, before, b, traces, True)
    assert not dest.exists()
    diagnostic = json.loads(next(tmp_path.glob("selection-rejected-*.json")).read_text())
    assert diagnostic["report"]["violations"][0]["type"] == "clearance"
    assert diagnostic["source_sha256"] == before["native_sha256"]
