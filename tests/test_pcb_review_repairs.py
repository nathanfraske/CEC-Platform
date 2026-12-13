"""Native manufacturing and field counterexamples for the board agent."""

import json
from pathlib import Path

import numpy as np
import pytest

from cec_toolkit.paths import sha
from cec_toolkit.receiving import examine
from cec_toolkit.runtime import invoke
import cec_thermal2d as th
from cec_thermal_validation import sweep

ROOT = Path(__file__).resolve().parents[1]
k = pytest.importorskip("pcbnew")


@pytest.mark.parametrize("bad", ["wall", "bore", "missing", "foil", "nan"])
def test_elmer_refuses_distorted_materials(bad):
    from cec_elmer_validation import check_geometry

    geometry = {
        "bore_mm2": 4.0,
        "meshed_bore_mm2": 4.01,
        "wall_mm2": 1.0,
        "meshed_wall_mm2": 1.005,
        "stack_mm": [["F.Cu", 0.07], [None, 0.3], ["B.Cu", 0.07]],
        "foils": {layer: dict(native_mm2=10, modeled_mm2=10.02) for layer in ("F.Cu", "B.Cu")},
    }
    check_geometry(geometry)
    if bad in ("wall", "bore"):
        geometry[f"meshed_{bad}_mm2"] *= 1.0259
    elif bad == "missing":
        del geometry["foils"]["B.Cu"]
    else:
        geometry["foils"]["F.Cu"]["modeled_mm2"] = float("nan") if bad == "nan" else 9
    with pytest.raises(ValueError):
        check_geometry(geometry)


def xy(x, y):
    return k.VECTOR2I(k.FromMM(x), k.FromMM(y))


def board_case(area, name, gap, bridge=False):
    work = area / name
    work.mkdir()
    b = k.BOARD()
    b.SetCopperLayerCount(2)
    edge = k.PCB_SHAPE(b)
    edge.SetShape(k.SHAPE_T_RECT)
    edge.SetStart(xy(0, 0))
    edge.SetEnd(xy(20, 12))
    edge.SetLayer(k.Edge_Cuts)
    b.Add(edge)
    net = k.NETINFO_ITEM(b, "BUS")
    b.Add(net)
    ids = []
    for ref, x in [("J_IN1", 3), ("J_OUT1", 17)]:
        fp = k.FOOTPRINT(b)
        fp.SetReference(ref)
        fp.Reference().SetVisible(False)
        fp.Value().SetVisible(False)
        b.Add(fp)
        p = k.PAD(fp)
        p.SetNumber("1")
        p.SetAttribute(k.PAD_ATTRIB_SMD)
        p.SetLayerSet(k.LSET.FrontMask())
        p.SetShape(k.PAD_SHAPE_RECT)
        p.SetSize(xy(1.6, 1.6))
        p.SetPosition(xy(x, 6))
        p.SetNet(net)
        fp.Add(p)
        ids.append(p.m_Uuid.AsString())
    edges = [(1, 10 - gap / 2), (10 + gap / 2, 19)] if gap else [(1, 19)]
    for xlo, xhi in edges:
        z = k.ZONE(b)
        z.SetLayer(k.F_Cu)
        z.SetNet(net)
        z.SetMinThickness(k.FromMM(0.1))
        z.SetLocalClearance(k.FromMM(0.15))
        z.SetPadConnection(k.ZONE_CONNECTION_FULL)
        z.SetIslandRemovalMode(k.ISLAND_REMOVAL_MODE_NEVER)
        z.Outline().NewOutline()
        for x, y in [(xlo, 2), (xhi, 2), (xhi, 10), (xlo, 10)]:
            z.Outline().Append(xy(x, y))
        b.Add(z)
    if bridge:
        t = k.PCB_TRACK(b)
        t.SetNet(net)
        t.SetLayer(k.F_Cu)
        t.SetStart(xy(8, 6))
        t.SetEnd(xy(12, 6))
        t.SetWidth(k.FromMM(0.2))
        b.Add(t)
    path = work / "coupon.kicad_pcb"
    assert k.SaveBoard(str(path), b)
    native = examine(path, work, refill=True, parity=False)
    assert native["unconnected_items"] == int(gap > 0 and not bridge)
    return path


def test_endpoint_parity_and_neck_after_refill(tmp_path):
    open_board = board_case(tmp_path, "open", 0.18)
    for pitch in (0.3, 0.4, 0.5):
        result = th.solve_board_thermal(str(open_board), grid_mm=pitch, net_currents={"BUS": 2.0})
        assert not result.meta["operation_complete"]
        assert "native_terminal_disconnected" in result.nets_dropped["BUS"]
        assert not result.meta.get("net_copper_joule_W")
    stable, neck = [
        sweep(
            th.solve_board_thermal,
            board_case(tmp_path, name, gap, link),
            grid_mm=0.5,
            net_currents={"BUS": 2.0},
            backend="cpu",
            nonlinear=False,
            rho_T=False,
        )
        for name, gap, link in [("solid", 0, False), ("neck", 0.18, True)]
    ]
    assert stable.meta["grid_convergence_verified"], stable.meta["mesh_review"]
    assert not neck.meta["grid_convergence_verified"]
    assert "copper_loss_or_drop:BUS" in neck.meta["mesh_review"]["errors"]
    for a, b in zip(
        stable.meta["mesh_review"]["runs"], neck.meta["mesh_review"]["runs"], strict=True
    ):
        assert a["usable"] and b["usable"] and b["copper_W"]["BUS"] > a["copper_W"]["BUS"] * 2
    assert stable.meta["energy_balance"]["balanced"]
    from cec_thermal_overlay import _blend_thermal_verdict

    assert _blend_thermal_verdict(stable, 30)[0] == "PASS"
    for basis in ("inferred_from_nets", "configured_envelope"):
        stable.meta["load_basis"] = basis
        assert _blend_thermal_verdict(stable, 30)[0] == "REVIEW"


def test_overlay_explicit_cooling_and_envelope(monkeypatch, tmp_path):
    import cec_thermal_overlay as overlay

    path = board_case(tmp_path, "overlay", 0)
    # Isolate the dashboard mode lookup from any external product heat contract.
    monkeypatch.setattr(overlay, "board_dielectric_config", lambda *a, **kw: None)
    monkeypatch.setattr(overlay, "board_fab_profile", lambda *a, **kw: None)
    monkeypatch.setattr(overlay, "_prepare_filled", lambda p, **kw: (p, {}))
    inputs = dict(
        configured_currents={"BUS": 2.0},
        configured_stackup=None,
        configured_endpoints=None,
        historical_cooling=None,
        heat_contract=dict(mapping_ok=True, component_power_W={}),
    )
    samples = []
    for coefficient in (None, 10.0, 40.0):
        result, _, _ = overlay._solve_thermal(
            str(path), grid_mm=0.5, ambient=25.0, h_eff=coefficient, preparation_inputs=inputs
        )
        report = overlay._thermal_operation_report(result)
        assert report["load_basis"] == "configured_envelope"
        assert report["energy_balance"]["linear_h_W_m2K"] == coefficient
        assert report["energy_balance"]["balanced"]
        assert overlay._blend_thermal_verdict(result, 30)[0] == "REVIEW"
        samples.append(result.max_T)
    assert samples[1] > samples[2] > 25.0


def test_native_thermal_tool(tmp_path):
    path = board_case(tmp_path, "solid", 0)
    original = sha(path)
    cfg = tmp_path / "load.json"
    cfg.write_text(
        json.dumps(
            {
                "thermal_modes": [
                    dict(
                        id="run",
                        grid_mm=0.5,
                        linear=True,
                        rise_limit_K=30.0,
                        scenario=dict(ambient=25.0, net_currents={"BUS": 2.0}, h_eff=15.0),
                    )
                ]
            }
        )
    )
    r = invoke("board_thermal", dict(board=str(path), profile=str(cfg)), tmp_path)
    assert r["ok"], r
    assert r["thermal"]["board_sha256"] == r["checked_board_sha256"]
    assert r["thermal"]["verdicts"] == {"run": "PASS"}, r
    assert sha(path) == original and not r["release_authority"]


def test_elmer_study_needs_both_refinements():
    from cec_elmer_validation import CASES, compare_rises

    peaks = {name: (8.0 if name.startswith("no-") else 6.0) for name in CASES}
    good = compare_rises(peaks)
    assert good["sensitivity_within_limits"] and good["fine_no_boss_minus_boss_K"] == 2.0
    for name, value in [("boss-5s", 6.1), ("no-boss-fine", 8.4), ("boss-coarse", 5.7)]:
        assert not compare_rises(peaks | {name: value})["sensitivity_within_limits"]
    del peaks["boss-5s"]
    with pytest.raises(ValueError):
        compare_rises(peaks)


def test_prism_reactions():
    from cec_elmer_validation import _reaction

    points = np.array([[[0, 0, 0], [1, 0, 0], [0, 1, 0], [0, 0, 2], [1, 0, 2], [0, 1, 2]]], float)
    v, q = _reaction(points, points[:, :, 2], np.array([3.0]))
    assert v[0] == 1.0
    assert q[0, :3].sum() == pytest.approx(-1.5)
    assert q[0, 3:].sum() == pytest.approx(1.5)
    _, q = _reaction(points, points[:, :, 0], np.array([1.0]))
    assert q[0, [1, 4]].sum() == pytest.approx(1.0)
    assert np.sum(q) == pytest.approx(0.0)


def test_skew_interior_and_fixed_delay_agree(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "experiments/route-ranker"))
    from electrical import _delay_extremum

    f = np.array([5.0e9])
    a, b = np.array([0.5 + 0j]), np.array([-0.5 + 0j])
    value, at = _delay_extremum(a, b, f, (-200.0, 200.0))
    assert value[0] == pytest.approx(0.0)
    assert abs(at[0]) == pytest.approx(100.0)
    value, at = _delay_extremum(a, b, f, (20.0, 20.0))
    assert value[0] == pytest.approx(20 * np.log10(np.sin(np.pi * 0.1)))


def test_native_receipt_cache_invalidates_tampering(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "experiments/route-ranker"))
    from receipts import receive_board

    path = board_case(tmp_path, "solid", 0.0)
    dest = tmp_path / "evidence"
    first = receive_board(path, dest, {})
    assert receive_board(path, dest, {}) == first
    file = dest / "drc.json"
    data = json.loads(file.read_text())
    data["violations"].append({"type": "sentinel", "severity": "error"})
    file.write_text(json.dumps(data))
    changed = sha(file)
    second = receive_board(path, dest, {})
    assert second["drc_sha256"] == sha(file) != changed
    assert second["errors"] == first["errors"]
    with pytest.raises(ValueError, match="changed"):
        receive_board(path, dest, {}, fingerprint="0" * 64)


def test_private_trial_protects_locked_via_diameter(tmp_path):
    from cec_toolkit.review import _preserved_contacts

    board = k.BOARD()
    board.SetCopperLayerCount(4)
    edge = k.PCB_SHAPE(board)
    edge.SetLayer(k.Edge_Cuts)
    edge.SetShape(k.SHAPE_T_RECT)
    edge.SetStart(xy(0, 0))
    edge.SetEnd(xy(12, 12))
    board.Add(edge)
    via = k.PCB_VIA(board)
    board.Add(via)
    via.SetPosition(xy(6, 6))
    via.SetLocked(True)
    via.SetDrill(k.FromMM(0.3))
    proof = []
    for diameter in (0.65, 0.65, 0.8):
        via.SetWidth(k.FromMM(diameter))
        path = tmp_path / f"locked-{len(proof)}.kicad_pcb"
        assert k.SaveBoard(str(path), board)
        proof.append(_preserved_contacts(path))
    assert proof[0] == proof[1] and proof[1] != proof[2]


def test_bulk_tip_trial_preserves_source_and_rejects_regression(tmp_path):
    b = k.BOARD()
    b.SetCopperLayerCount(2)
    edge = k.PCB_SHAPE(b)
    edge.SetLayer(k.Edge_Cuts)
    edge.SetShape(k.SHAPE_T_RECT)
    edge.SetStart(xy(0, 0))
    edge.SetEnd(xy(20, 20))
    b.Add(edge)
    n = k.NETINFO_ITEM(b, "A")
    b.Add(n)
    for i, (x, y) in enumerate([(4, 10), (16, 10), (10, 6)]):
        fp = k.FOOTPRINT(b)
        fp.SetReference(f"U{i + 1}")
        fp.Reference().SetVisible(False)
        fp.Value().SetVisible(False)
        b.Add(fp)
        pad = k.PAD(fp)
        pad.SetNumber("1")
        pad.SetAttribute(k.PAD_ATTRIB_SMD)
        pad.SetShape(k.PAD_SHAPE_CIRCLE)
        pad.SetLayerSet(k.LSET.FrontMask())
        pad.SetSize(xy(0.8, 0.8))
        pad.SetPosition(xy(x, y))
        pad.SetNet(n)
        fp.Add(pad)
    for a, z in [((4, 10), (16, 10)), ((10, 6), (10, 10.45))]:
        t = k.PCB_TRACK(b)
        t.SetLayer(k.F_Cu)
        t.SetWidth(k.FromMM(0.2))
        t.SetNet(n)
        t.SetStart(xy(*a))
        t.SetEnd(xy(*z))
        b.Add(t)
    path = tmp_path / "tee.kicad_pcb"
    assert k.SaveBoard(str(path), b)
    original = sha(path)
    (tmp_path / "pcb-review-profile.json").write_text(
        json.dumps(
            dict(
                format="cec.pcb-review.v1",
                critical_nets=["A"],
                route_limits={"A": {"min_width_mm": 0.19, "max_vias": 0}},
            )
        )
    )

    def run(name, **args):
        result = invoke(name, args, tmp_path)
        assert result["ok"], result
        return result

    first = run("bulk_begin", board=str(path), intent="inspect")
    session = first["session"]
    r = run("bulk_receive", session=session)
    assert r["review_scope"]["route_limits"] == "assessed"
    rows = json.loads(Path(r["repair_queue"]["report"]).read_text())["rows"]
    (uid,) = [q["id"] for q in rows if q["rule"] == "trace_overshoot_stub"]
    improved = run(
        "bulk_trim_stub",
        session=session,
        expected_revision=first["revision"],
        trim_id=uid,
        intent="trim unlocked tip",
    )
    assert improved["accepted"] and not improved["release_authority"], improved
    assert uid in improved["disappeared"]
    bad = run(
        "bulk_trial",
        session=session,
        expected_revision=improved["revision"],
        board=str(path),
        intent="negative control",
    )
    assert not bad["accepted"] and "new_engineering_findings" in bad["reasons"]
    assert run("bulk_history", session=session)["revision"] == improved["revision"]
    assert original == sha(path)


@pytest.mark.parametrize("failure", ["exception", "invalid"])
def test_face_clip_retry_preserves_exact_gap_and_throat(monkeypatch, failure):
    import shapely as sh
    import cec_thermal_faces as faces

    grid = th.Grid(0, 0, 3, 1, 1)
    mask = np.ones((grid.ny, grid.nx), dtype=bool)
    mask[1] = False
    metal = sh.union_all([sh.box(0, 0.25, 1.5, 0.75), sh.box(2.1, 0, 3, 1)])
    bad = sh.Polygon([(0, 0), (1, 1), (1, 0), (0, 1)])
    assert not bad.is_valid

    def fail(*args):
        if failure == "exception":
            raise sh.errors.GEOSException("Invalid number of points in LinearRing")
        return bad

    monkeypatch.setattr(sh, "clip_by_rect", fail)
    widths, audit = faces.face_widths(metal, mask, grid, lambda: None)
    assert widths[0, 0] == pytest.approx(0.5) and widths[0, 1] == 0
    assert audit["exact_clip_retries"] == 3
    with pytest.raises(ValueError, match="invalid_sheet_metal"):
        faces.face_widths(bad, mask, grid, lambda: None)
    monkeypatch.setattr(sh, "intersection", lambda *a, **kw: bad)
    with pytest.raises(ValueError, match="invalid_exact_clip"):
        faces.face_widths(metal, mask, grid, lambda: None)
