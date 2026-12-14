"""Real native buses and robust shared-reference allocation regressions."""

from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import sys

import pytest
import pcbnew as pcb
from shapely.geometry import box

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from cec_bus_corridors import Choice, allocate, choose, expand_corridors  # noqa: E402
from cec_bus_timing import analyze, constraints, reference_window, solve, validate  # noqa: E402
from cec_timed_copper import apply  # noqa: E402

EXAMPLE = ROOT / "docs/examples/bus-timing"
spec = importlib.util.spec_from_file_location("bus_example", EXAMPLE / "make_board.py")
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


def load(name):
    return json.loads((EXAMPLE / name).read_text())


@pytest.fixture
def adc(tmp_path):
    board = tmp_path / "adc.kicad_pcb"
    fixture.write(board)
    return board, load("adc-profile.json"), load("adc-sections.json")


def test_native_barrel_only_traversed_depth_and_package(adc):
    board, profile, sections = adc
    result, _, _ = analyze(board, profile, sections)
    assert result["counts"] == {"within": 1, "exceeds": 3}
    c = result["channels"]["C"]["legs"][0]
    assert c["foil_and_barrel_mm"] == pytest.approx({"F.Cu": 6, "In2.Cu": 13, "barrel": 2.2})
    assert c["board_ps"] == pytest.approx(6 * 6 + 13 * 7 + 2.2 * 6)
    assert c["arrival_ps"] == pytest.approx([141.2, 141.6, 142.0])
    assert result["plan"]["minimum_worst_excess_ps"] == pytest.approx(0)
    assert result["channels"]["A"]["effective_shift_ps"][0] == pytest.approx(0)
    assert c["obstacle_free_lower_bound_ps"] == pytest.approx(19 * 6)
    assert result["all_paths_measured"]


def test_differential_mean_independent_package_corners_and_internal_skew(adc):
    board, p, sections = adc
    clock = p["channels"]["SAMPLE"]
    clock["legs"].append(p["channels"].pop("D")["legs"][0])
    clock["legs"][1]["source_ps"] = [2, 2.2, 2.4]
    clock["pair_skew_ps"] = 3
    p["groups"][0]["members"].remove("D")
    r, _, _ = analyze(board, p, sections)
    assert r["channels"]["SAMPLE"]["arrival_ps"] == pytest.approx([121.5, 121.9, 122.3])
    assert r["channels"]["SAMPLE"]["p_minus_n_ps"] == pytest.approx([-1.8, -1.0, -0.2])
    assert r["channels"]["SAMPLE"]["pair_within"]
    assert r["comparisons"][0]["offset_ps"] == pytest.approx([-13.3, -12.5, -11.7])
    p["channels"]["SAMPLE"]["pair_skew_ps"] = 0.1
    r, _, _ = analyze(board, p, sections)
    assert not r["modeled_closure_possible"]
    clock["legs"][1]["net"] = clock["legs"][0]["net"]
    with pytest.raises(ValueError, match="distinct physical"):
        validate(p)


@pytest.mark.parametrize("returning", [False, True])
def test_flashed_via_access_cannot_qualify_an_overlapping_returning_tune(adc, returning):
    board, profile, sections = adc
    native = pcb.LoadBoard(str(board))
    incoming = next(
        t for t in native.GetTracks()
        if not isinstance(t, pcb.PCB_VIA) and t.GetNetname() == "C"
        and t.GetLayer() == pcb.F_Cu and t.GetStart() == fixture.xy(4, 18)
    )
    near_annulus = fixture.xy(6.9, 18)
    incoming.SetEnd(near_annulus)
    far = fixture.xy(6.6, 20)
    for start, end in ([(near_annulus, far), (far, fixture.xy(7, 18))] if returning else []):
        track = pcb.PCB_TRACK(native)
        track.SetNet(incoming.GetNet())
        track.SetLayer(pcb.F_Cu)
        track.SetWidth(incoming.GetWidth())
        track.SetStart(start)
        track.SetEnd(end)
        native.Add(track)
    native.BuildConnectivity()
    pcb.SaveBoard(str(board), native)

    result, _, _ = analyze(board, profile, sections)
    copper = result["channels"]["C"]["legs"][0]
    assert copper["native_continuity"]
    if returning:
        assert copper["status"] == "ambiguous" and not copper["centerline_cycles"]
        assert copper["planar_shortcuts"][0]["nominal_bypass_mm"] > 3
        assert "board_ps" not in copper and "arrival_ps" not in copper
        assert not result["all_paths_measured"] and not result["modeled_closure_possible"]
    else:
        assert copper["status"] == "ok" and not copper["planar_shortcuts"]
        assert copper["foil_and_barrel_mm"]["F.Cu"] == pytest.approx(6)
        assert copper["board_ps"] == pytest.approx(6 * 6 + 13 * 7 + 2.2 * 6)


def test_open_and_parallel_copper_fail_closed(adc):
    board, p, sections = adc
    b = pcb.LoadBoard(str(board))
    track = next(t for t in b.GetTracks() if t.GetNetname() == "A")
    b.Remove(track)
    pcb.SaveBoard(str(board), b)
    r, _, _ = analyze(board, p, sections)
    assert r["comparisons"][0]["status"] == "unresolved"
    assert not r["modeled_closure_possible"]
    b.Add(track)
    n = b.FindNet("A")
    for a, z in [((4, 6), (12, 8)), ((12, 8), (22, 6))]:
        t = pcb.PCB_TRACK(b)
        t.SetNet(n)
        t.SetLayer(pcb.F_Cu)
        t.SetStart(fixture.xy(*a))
        t.SetEnd(fixture.xy(*z))
        t.SetWidth(pcb.FromMM(0.2))
        b.Add(t)
    b.BuildConnectivity()
    pcb.SaveBoard(str(board), b)
    r, _, _ = analyze(board, p, sections)
    assert r["channels"]["A"]["legs"][0]["status"] == "ambiguous"


def test_shared_reference_cost_and_irreducible_distribution():
    groups = [
        {"name": n, "reference": "clock", "window_ps": [-1, 1], "members": [n]} for n in ("x", "y")
    ]
    p = {
        "groups": groups,
        "channels": {
            "x": {"shift_ps": [0, 20], "change_cost": 5},
            "y": {"shift_ps": [0, 20], "change_cost": 5},
            "clock": {"shift_ps": [-20, 0]},
        },
    }
    chan = {
        n: dict(status="ok", arrival_ps=[v] * 3) for n, v in (("x", 0), ("y", 0), ("clock", 10))
    }
    rows = constraints(p, chan)
    result = solve(p, rows)
    assert result["channel_shift_ps"] == pytest.approx({"x": 0, "y": 0, "clock": -9}, abs=1e-6)
    win = reference_window(groups[0], rows[:1], p["channels"])
    assert win["feasible_reference_shift_ps"] == [-11, 0]
    chan["x"]["arrival_ps"] = [0, 5, 10]
    rows = constraints(p, chan)
    assert solve(p, rows)["minimum_worst_excess_ps"] == pytest.approx(4)
    assert reference_window(groups[0], rows[:1], p["channels"])["incompatible_package_windows"] == [
        "x"
    ]


def test_grid_assignment_and_collision_objective():
    cfg, p = load("adc-corridors.json"), load("adc-profile.json")
    areas = expand_corridors(cfg, p)
    assert [a["channels"] for a in areas] == [["A"], ["B"], ["C"], ["D"]]
    assert areas[-1]["bounds_mm"] == pytest.approx([3, 21.1, 25, 26.9])
    cfg["arrays"][0]["cells"][2] = {"groups": ["sample-data"]}
    assert expand_corridors(cfg, p)[2]["channels"] == ["A", "B", "C", "D"]
    cfg["arrays"][0]["row_step_mm"] = [0, 3]
    with pytest.raises(ValueError, match="Overlapping"):
        expand_corridors(cfg, p)

    def candidate(n, xx, area, gain):
        return Choice(n, n, "pocket", "F.Cu", n, 5, box(xx, 0, xx + 1, 1), [], area, gain)

    candidates = [candidate("x", 0, 1, 1), candidate("x", 3, 1.3, 1), candidate("y", 0.5, 1, 2)]
    assert choose(candidates) == candidates[1:]


def test_native_grid_tuning_and_geometry_guard(adc, tmp_path):
    board, p, sections = adc
    before, native, tracks = analyze(board, p, sections)
    before.update(profile_sha256="example", sections_sha256="example")
    rects = tmp_path / "rects.json"
    rects.write_text(json.dumps(load("adc-corridors.json")))
    out = tmp_path / "tuned"
    original = sha256(board.read_bytes()).hexdigest()
    allocate(board, p, sections, rects, out, before, native, tracks)
    alloc = json.loads((out / "allocation.json").read_text())
    assert alloc["after_counts"] == {"within": 3, "exceeds": 1}
    assert {s["channel"] for s in alloc["selected"]} == {"A", "B"}
    assert sha256(board.read_bytes()).hexdigest() == original
    assert (
        json.loads((out / "after.json").read_text())["native_sha256"]
        == sha256((out / board.name).read_bytes()).hexdigest()
    )
    replay = tmp_path / "replay" / board.name
    assert set(apply(board, out / "copper-patch.json", replay)) == {"A", "B"}
    assert analyze(replay, p, sections)[0]["counts"] == alloc["after_counts"]
    cfg = load("adc-corridors.json")
    cfg["source_sha256"] = "other-revision"
    rects.write_text(json.dumps(cfg))
    with pytest.raises(ValueError, match="different board"):
        allocate(board, p, sections, rects, tmp_path / "bad", before, native, tracks)


def test_no_filled_reference_leaves_original_copper_unchanged(adc, tmp_path):
    board, profile, sections = adc
    cfg = load("adc-corridors.json")
    cfg["arrays"][0]["template"]["reference_layers"] = ["In2.Cu"]
    rects = tmp_path / "unreferenced.json"
    rects.write_text(json.dumps(cfg))
    before, native_board, routes = analyze(board, profile, sections)
    before.update(profile_sha256="unit", sections_sha256="unit")
    output = tmp_path / "refused"
    allocate(board, profile, sections, rects, output, before, native_board, routes)
    report = json.loads((output / "allocation.json").read_text())
    assert not report["selected"]
    assert report["after_counts"] == report["before_counts"]
    assert (output / board.name).read_bytes() == board.read_bytes()


def test_shared_tap_edits_and_bad_package_values_are_rejected():
    profile = load("adc-profile.json")
    c = profile["channels"]["C"]
    profile["channels"]["next tap"] = {"target_ohm": 50, "legs": [dict(c["legs"][0], sink="RX.20")]}
    with pytest.raises(ValueError, match="Multiple taps"):
        validate(profile)
    c["shift_ps"] = [0, 0]
    validate(profile)
    c["legs"][0]["source_ps"] = [0.0, float("nan"), 4.0]
    with pytest.raises(ValueError, match="Package delay"):
        validate(profile)


@pytest.mark.parametrize("split", [False, True])
def test_timing_loop_is_independent_of_native_partition(adc, split):
    from cec_bus_routing import NativeFlight
    path, profile, sections = adc
    board = pcb.LoadBoard(str(path))
    route = next(t for t in board.GetTracks() if t.GetNetname() == "A")
    if split:
        route.SetEnd(pcb.VECTOR2I_MM(9, 6))
    for seq in [[(9, 6), (9, 7), (16, 7), (16, 6)], [(9, 6), (16, 6), (22, 6)] if split else []]:
        for a, b in zip(seq, seq[1:]):
            t = pcb.PCB_TRACK(board)
            t.SetNet(board.FindNet("A"))
            t.SetLayer(pcb.F_Cu)
            t.SetWidth(route.GetWidth())
            t.SetStart(pcb.VECTOR2I_MM(*a))
            t.SetEnd(pcb.VECTOR2I_MM(*b))
            board.Add(t)
    assert pcb.SaveBoard(str(path), board)
    reader = NativeFlight(path, profile, sections)
    result, _ = reader.trace(profile["channels"]["A"]["legs"][0])
    assert result["status"] == "ambiguous" and result["centerline_cycles"] == 1
