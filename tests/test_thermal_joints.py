"""Conservation, signed exchange, drilled projection and explicit split connectors."""

from dataclasses import replace
import hashlib
from types import SimpleNamespace

import numpy as np
import pytest
import shapely as sh

import cec_thermal_joints as j
from cec_toolkit.intent_flow import compile_modes


SPEC = dict(current_A=10, Rhot_ohm=0.01, ga_W_K=1, gb_W_K=3)


def test_isothermal_heat_split_and_hot_to_cold_at_zero_current():
    r = j.joint_flux(40, 40, **SPEC)
    assert (r["Tjoint_C"], r["qa_W"], r["qb_W"]) == (40.25, 0.25, 0.75)
    r = j.joint_flux(40, 20, 0, 0.01, 1, 3)
    assert (r["Tjoint_C"], r["qa_W"], r["qb_W"]) == (25, -15, 15)
    swapped = j.joint_flux(20, 40, 0, 0, 3, 1)
    assert (swapped["Tjoint_C"], swapped["qa_W"], swapped["qb_W"]) == (25, 15, -15)


@pytest.mark.parametrize(
    "key,value",
    [
        ("current_A", True),
        ("current_A", -1),
        ("current_A", 1e300),
        ("Rhot_ohm", -1),
        ("ga_W_K", 0),
        ("gb_W_K", -1),
        ("Ta_C", -274),
        ("Ta_C", float("nan")),
        ("Tb_C", float("inf")),
        ("Rhot_ohm", "0.1"),
    ],
)
def test_quantities(key, value):
    with pytest.raises(ValueError):
        j.joint_flux(**(dict(SPEC, Ta_C=20, Tb_C=20) | {key: value}))


def register(tmp_path, contents="T1,J1,Q1\nT2,J2,COM\n", **changes):
    path = tmp_path / "register.csv"
    path.write_text("Main,Output,Net\n" + contents, encoding="utf-8")
    args = dict(
        expected_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        nets={"Q1", "COM"},
        expected_count=2,
        a_count=2,
    )
    return j.read_register(path, **(args | changes))


def test_registration_is_exact_even_with_shared_returns(tmp_path):
    reg = register(tmp_path, "T1,J1,Q1\nT2,J2,COM\nT3,J3,COM\nS1,S2,STBY\n", expected_count=3)
    assert reg["T3"] == j.Mate("COM", "T3.1", "J3.1", 2)
    with pytest.raises(ValueError, match="sha256"):
        register(tmp_path, expected_sha256="0" * 64)
    for bad in (
        "T1,J1,Q1\n",
        "T1,J1,Q1\nT1,J2,COM\n",
        "T1,J1,Q1\nT2,J1.1,COM\n",
        "T1,J1,Q1\nT2,J2,Q1\n",
        "T1,J1,Q1\nT2,,COM\n",
    ):
        with pytest.raises(ValueError):
            register(tmp_path, bad)


def fixture(side, *, role=None, count=2, power=None, missing=False, active=True):
    # Two disjoint, unequal lands on A. The first loses half of its area to
    # a hole. The second occupies two cells. B has a separate one-cell grid.
    a = side == "a"
    reg = j._register({"joint": j.Mate("COM", "T.1", "J.1", count, 1)})
    shapes = (
        [sh.box(0, 0, 1, 1).difference(sh.box(0.1, 0.1875, 0.9, 0.8125)), sh.box(1.5, 0, 3, 1)]
        if a
        else [sh.box(0, 0, 1, 1)]
    )
    rows = [
        dict(
            ref="T" if a else "J",
            pad="1",
            uuid=str(i),
            layer="F.Cu",
            side=role or ("sink" if a else "src"),
        )
        for i in range(len(shapes))
    ]
    lands = {p["uuid"]: s for p, s in zip(rows, shapes)}
    if missing:
        del lands["0"]
    total = 3 if a else 1
    from cec_thermal_layered import Grid

    grid = Grid(sh.box(0, 0, total, 1), ["F.Cu"], 1.0)
    H = dict(grid=grid, mask=np.full(total, active, bool), contacts={"T": None})
    model = dict(
        z={"F.Cu": 0},
        proof={"COM": dict(selected_pads=rows)},
        sheets={"COM": [("F.Cu", None, {}, lands)]},
    )
    return j._project(model, H, reg, side, side * 64, power or {})


def test_actual_overlap_weights_reciprocal_and_sparse_equivalence():
    a, b = fixture("a"), fixture("b")
    loads = {"joint": SPEC}
    t = np.array([10.0, 20.0, 45.0, 21.0])
    qa, qb, report = j.evaluate(a, b, loads, t[:3], t[3:])
    row = report["contacts"]["joint"]
    assert row["a"]["area_mm2"] == pytest.approx(2)
    assert row["Ta_C"] == pytest.approx(30)
    assert row["a"]["span_K"] == 35
    assert row["a"]["opposed_area_fraction"] == pytest.approx(0.5)
    assert row["b"]["opposed_area_fraction"] == 0
    assert qa == pytest.approx(-6.5 * np.array([0.25, 0.25, 0.5]))
    assert qb == pytest.approx([7.5])
    assert report["loss_W"] == 1 and not report["release_authority"]
    assert not report["branch_currents_verified"]
    B, g, q = j.linear_terms(a, b, loads)
    A = B.T @ B.multiply(g[:, None])
    assert A.toarray() == pytest.approx(A.T.toarray())
    assert A @ np.ones(4) == pytest.approx(np.zeros(4))
    assert q - A @ t == pytest.approx(np.r_[qa, qb])
    assert np.min(np.linalg.eigvalsh(A.toarray())) > -1e-12


def test_reduced_operator_matches_uneliminated_joint_with_unequal_board_cooling():
    a, b = fixture("a"), fixture("b")
    B, g, q = j.linear_terms(a, b, {"joint": SPEC})
    ambient = 20.0
    cooling = np.array([0.1, 0.3, 0.5, 0.8])
    other = np.array([1.0, 0.1, 0.0, 0.6])
    T = np.linalg.solve(np.diag(cooling) + (B.T @ B.multiply(g[:, None])).toarray(), other + q)
    # Independent five-node linear system with explicit joint temperature.
    wa = np.array([0.25, 0.25, 0.5, 0.0, -1.0])
    wb = np.array([0.0, 0.0, 0.0, 1.0, -1.0])
    full = np.diag(np.r_[cooling, 0.0]) + np.outer(wa, wa) + 3 * np.outer(wb, wb)
    direct = np.linalg.solve(full, np.r_[other, 1.0])
    assert T == pytest.approx(direct[:4])
    assert cooling @ T == pytest.approx(other.sum() + 1.0)
    _, _, ledger = j.evaluate(a, b, {"joint": SPEC}, T[:3] + ambient, T[3:] + ambient)
    assert ledger["contacts"]["joint"]["Tjoint_C"] == pytest.approx(direct[-1] + ambient)


def test_guarded_projection_and_loads():
    for bad in [dict(count=1), dict(power={"T": 0.1}), dict(missing=True), dict(active=False)]:
        with pytest.raises(ValueError):
            fixture("a", **bad)
    a, b = fixture("a"), fixture("b")
    loads = {"joint": SPEC}
    for bad in [{}, dict(loads, extra=SPEC), {"joint": dict(SPEC, Rhot_mOhm=10)}]:
        with pytest.raises(ValueError):
            j.evaluate(a, b, bad, np.zeros(3), np.zeros(1))
    for bad in [fixture("b", role="sink"), a, replace(b, register=())]:
        with pytest.raises(ValueError):
            j.evaluate(a, bad, loads, np.zeros(3), np.zeros(1))
    with pytest.raises(ValueError, match="temperature_field"):
        j.evaluate(a, b, loads, np.zeros(2), np.zeros(1))
    with pytest.raises(ValueError, match="joint_heat_balance"):
        j.evaluate(
            replace(a, weights={"joint": (np.array([0]), np.array([0.8]))}),
            b,
            loads,
            np.zeros(3),
            np.zeros(1),
        )


def test_current_and_native_bank_mismatch():
    a, b = fixture("a"), fixture("b")
    row = a.evidence["joint"]
    branch = dict(refs=["T"], pad_uuids=["0", "1"], amps=8.0, layers=["F.Cu"])
    scenario = dict(
        src_sink_override={"COM": dict(sink_branches_A=[branch])}, net_currents={"COM": 8.0}
    )
    row["current_A"] = j._branch(scenario, row)
    with pytest.raises(ValueError, match="joint_branch_current"):
        j.evaluate(a, b, {"joint": SPEC}, np.zeros(3), np.zeros(1))
    branch["amps"] = 7.0
    with pytest.raises(ValueError, match="joint_branch_total"):
        j._branch(scenario, row)
    branch["pad_uuids"] = ["0"]
    with pytest.raises(ValueError, match="joint_branch_mismatch"):
        j._branch(scenario, row)


def test_two_contacts_on_same_connector_and_net_keep_their_currents_separate():
    banks = [
        dict(refs=["J1"], pad_uuids=[uid], amps=a, layers=["F.Cu"])
        for uid, a in (("u7", 3), ("u8", 5))
    ]
    scenario = dict(src_sink_override={"COM": dict(src_branches_A=banks)}, net_currents={"COM": 8})
    row = dict(net="COM", role="src", layer="F.Cu", terminal="J1.7", pad_ids=["u7"])
    assert j._branch(scenario, row) == 3
    assert j._branch(scenario, dict(row, terminal="J1.8", pad_ids=["u8"])) == 5
    banks[1]["pad_uuids"].append("u7")
    with pytest.raises(ValueError, match="joint_branch_mismatch"):
        j._branch(scenario, row)


def test_twelve_contacts_heated_once_prescribed_asymmetric_currents():
    losses = []
    for amps in (4, 6, 7, 8, 9, 10):
        for _ in ("out", "return"):
            row = j.joint_flux(30, 31, amps, 0.001, 0.025, 0.025)
            assert row["contact_drop_mV"] == pytest.approx(amps)
            losses.append(row["qa_W"] + row["qb_W"])
    assert len(losses) == 12 and sum(losses) == pytest.approx(
        2 * (16 + 36 + 49 + 64 + 81 + 100) * 0.001
    )


def test_external_source_requires_exact_pair_and_does_not_own_any_heat():
    def bank(ref):
        return [dict(ref=ref, uuid=ref + ".1")]

    paths = dict(
        out=dict(net="Q1", role="power", source=bank("J10"), sink=bank("WP1")),
        back=dict(net="COM", role="return", source=bank("WC1"), sink=bank("J16")),
    )
    loop = dict(out=["out"], back=["back"], max_A=10, external_load=["WP1", "WC1"])
    mode = dict(
        currents_A={"one": 8},
        grid_mm=0.4,
        rise_limit_K=30,
        linear=True,
        boundary=dict(ambient=25, h_eff=15, t_plating_um=20),
    )
    data = dict(
        circuits={"one": loop},
        source_limits_A={"J10": 10},
        budgets={net: {"max_A": 10} for net in ("Q1", "COM")},
        modes={"test": mode},
    )
    with pytest.raises(ValueError, match="Open equipment"):
        compile_modes(data, paths)
    for bad in (["J16", "J10"], ["J10", "J15"], ["J10", "J10"], ["J10"], []):
        loop["external_source"] = bad
        with pytest.raises(ValueError):
            compile_modes(data, paths)
    loop["external_source"] = ["J10", "J16"]
    modes, alloc = compile_modes(data, paths)
    assert alloc["test"]["source_draw_A"] == {"J10": 8}
    assert alloc["test"]["series_W"] == modes[0]["scenario"]["component_power"] == {}
    assert modes[0]["scenario"]["net_currents"] == {"Q1": 8, "COM": 8}
    data["source_limits_A"]["J10"] = 6
    with pytest.raises(ValueError, match="Source limit exceeded"):
        compile_modes(data, paths)
    data["source_limits_A"]["J10"] = 10
    paths["extra"] = dict(net="Q2", role="power", source=bank("J12"), sink=bank("WP1"))
    loop["out"].append("extra")
    with pytest.raises(ValueError, match="Open equipment"):
        compile_modes(data, paths)


def test_native_projection_uses_both_pads_and_refuses_incomplete_scope(tmp_path):
    import pcbnew as k
    import cec_swig_guard
    import cec_thermal_planes as planes
    import cec_thermal_layered as heat
    from test_thermal_raster_topology import _board

    cec_swig_guard.pin()
    board, tracks, pads = _board()
    fp = pads[0].GetParentFootprint()
    pad = k.PAD(fp)
    pad.SetNumber("91")
    pad.SetNet(pads[0].GetNet())
    pad.SetAttribute(k.PAD_ATTRIB_SMD)
    pad.SetLayerSet(pads[0].GetLayerSet())
    pad.SetShape(k.PAD_SHAPE_CIRCLE)
    pad.SetSize(pads[0].GetSize())
    pad.SetPosition(tracks[0].GetEnd())
    fp.Add(pad)
    path = tmp_path / "bank.kicad_pcb"
    assert k.SaveBoard(str(path), board)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    net = "RENAMED_NATIVE_RAIL"
    contacts = dict(refs_src=["SOURCE_X"], refs_sink=["LOAD_Y"])
    scenario = dict(
        net_currents={net: 1},
        src_sink_override={net: contacts},
        stackup_oz={"F.Cu": 1.0, "B.Cu": 1.0},
        dielectric_mm={("F.Cu", "B.Cu"): 1.5},
    )

    def silent(*args):
        pass

    model = planes.extract(path, scenario, silent)
    foils, _ = planes.heat_geometry(path, model, {}, silent)
    H = heat.assemble(model, foils, {}, 0.125, 32, 20, silent)
    register = {"one": j.Mate(net, "SOURCE_X.91", "J1.1", 2)}
    result = j.bind_side(path, digest, model, H, register, "a", component_power={})
    ids = result.evidence["one"]["pad_ids"]
    assert len(ids) == 2
    assert result.evidence["one"]["area_mm2"] == pytest.approx(2 * np.pi * 0.15**2, rel=0.02)
    with pytest.raises(ValueError, match="sha256"):
        j.bind_side(path, "0" * 64, model, H, register, "a", component_power={})
    with pytest.raises(ValueError, match="board_model"):
        j.bind_side(
            path, digest, dict(model, native_epoch="stale"), H, register, "a", component_power={}
        )
    # Even a consistent single-pad electrical selection and declaration
    # cannot silently omit the other physical member of a repeated bank.
    contacts["source_pad_uuids"] = ids[:1]
    subset = planes.extract(path, scenario, silent)
    register["one"] = replace(register["one"], a_count=1)
    with pytest.raises(ValueError, match="native_bank_mismatch"):
        j.bind_side(path, digest, subset, H, register, "a", component_power={})
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest


def test_feedback_and_signed_heat_with_two_different_ambients():
    from scipy import sparse
    from cec_toolkit import thermal_joints as tool

    pytest.importorskip("pyamg")
    register = j._register({"p": j.Mate("P", "X.1", "Y.1"), "r": j.Mate("R", "X.2", "Y.2")})
    loads = dict.fromkeys(("p", "r"), SPEC)
    grid = SimpleNamespace(
        n=2,
        total=2,
        layers=["F.Cu"],
        dims=(2, 1),
        step=(1.0, 1.0),
        origin=(0.0, 0.0),
        point=lambda k: [k, 0],
    )
    plates = []
    ambient = [50.0, 20.0]
    for i, label in enumerate("ab"):
        weights, evidence = {}, {}
        for n, (key, mate) in enumerate(register):
            weights[key] = np.array([n]), np.ones(1)
            evidence[key] = dict(net=mate.net, current_A=10.0, role="src" if n == i else "sink")
        bound = j.Side(label, label * 64, register, 2, weights, evidence)

        def update(temp):
            power = 1 + 0.004 * (temp - 20)
            fields = {
                net: dict(total_W=float(w), bank_potentials={}, contact_support_span_mV=1.0)
                for net, w in zip("PR", power)
            }
            return power, fields

        plates.append(
            dict(
                grid=grid,
                mask=np.ones(2, bool),
                side=bound,
                rise=np.ones(2),
                ambient=ambient[i],
                cooling=np.ones(2),
                fixed=np.zeros(2),
                A=sparse.eye(2),
                watts=np.ones(2),
                pitch=0.4,
                currents={"P": 10.0, "R": 10.0},
                update=update,
                limit=30,
                map_sha256="test",
            )
        )
    result = tool._solve(plates, loads)
    # One independent three-node circuit per contact. The heat generation
    # on each board is 1 W at 20 C and increases by 4 mW/K.
    K = np.array([[2 - 0.004, 0, -1], [0, 4 - 0.004, -3], [-1, -3, 4.0]])
    va, vb, vj = np.linalg.solve(K, [50 + 1 - 0.08, 20 + 1 - 0.08, 1])
    assert result["peak_joint_C"] == pytest.approx(vj, abs=1e-5)
    assert result["boards"]["a"]["peak_C"] == pytest.approx(va, abs=1e-5)
    assert result["boards"]["b"]["peak_C"] == pytest.approx(vb, abs=1e-5)
    assert abs(result["combined_residual_W"]) < 1e-9
    assert result["ledger"]["qa_W"] < 0
    assert result["iterations"][0]["frozen"] and not result["iterations"][-1]["frozen"]
    plates[0]["currents"]["R"] = 11.0
    with pytest.raises(ValueError, match="unmapped_branch"):
        tool._interface(plates)
    plates[0]["side"].evidence["r"]["net"] = "P"
    with pytest.raises(ValueError, match="opposing_roles_on_net"):
        tool._interface(plates)


def test_field_hash_grid_and_power_ledger_are_bound(tmp_path):
    from cec_toolkit import thermal_joints as tool

    grid = SimpleNamespace(layers=["F.Cu"], dims=(2, 1), step=(1.0, 1.0), origin=(0.0, 0.0))
    H = dict(mask=np.array([True, False]), grid=grid)
    path = tmp_path / "fields-0.npz"
    np.savez(
        path,
        rise_K=[[[10.0, np.nan]]],
        applied_W=[[[0.7, 0.0]]],
        layers=grid.layers,
        board_sha256="native",
        origin_mm=grid.origin,
        spacing_mm=grid.step,
    )
    row = dict(rise_K=10.0, energy={"thermal_input_W": 0.7})
    entry = dict(sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    rise, watts = tool._checkpoint(path, entry, "native", H, row)
    assert rise[0] == 10.0 and watts[0] == 0.7
    with pytest.raises(ValueError, match="registration"):
        tool._checkpoint(path, entry, "wrong", H, row)
    with pytest.raises(ValueError, match="field_ledger"):
        tool._checkpoint(path, entry, "native", H, dict(row, rise_K=11.0))
    with pytest.raises(ValueError, match="field_hash"):
        tool._checkpoint(path, {"sha256": "wrong"}, "native", H, row)


def test_failed_later_grid_retains_original_holds_and_previous_grid(tmp_path, monkeypatch):
    import json
    from cec_toolkit import thermal_joints as tool
    from cec_toolkit.catalog import TOOLS

    name = "board_thermal_joints"
    args = {param.name: param.name for param in TOOLS[name].params}
    for path in args.values():
        (tmp_path / path).write_text("{}")
    profile = dict(
        format="cec.thermal-joints.v1",
        board_sha256=dict(a="a" * 64, b="b" * 64),
        mode="mode",
        register={"x": dict(net="COM", a="T.1", b="J.1")},
        loads={"x": SPEC},
    )
    (tmp_path / "profile").write_text(json.dumps(profile))
    mesh = dict(
        requested_grids_mm=[0.8, 0.56, 0.4],
        summary=dict(status="limits_exceeded", limit_findings=["rise_limit_exceeded"]),
    )
    for key in ("mesh_report", "mate_mesh_report"):
        (tmp_path / key).write_text(json.dumps(mesh))
    monkeypatch.setattr(tool, "_study", lambda *args: dict(mesh=mesh, folder=tmp_path))
    (tmp_path / "fields-0.npz").write_bytes(b"map")

    def plate(study, register, i, log):
        if i:
            raise ValueError("unresolved_at_second_grid")
        return dict(map_sha256=hashlib.sha256(b"map").hexdigest())

    monkeypatch.setattr(tool, "_plate", plate)
    from cec_toolkit import thermal_joint_checks

    monkeypatch.setattr(thermal_joint_checks, "review", lambda *args: None)
    monkeypatch.setattr(tool, "_solve", lambda *args: dict(peak_joint_C=85.0))
    with pytest.raises(ValueError, match="unresolved_at_second_grid"):
        tool.run(tmp_path, args, tmp_path)
    result = json.loads((tmp_path / "thermal-joints.json").read_text())
    assert not result["qualified"] and not result["release_authority"]
    assert result["status"] == "incomplete" and result["current_grid_mm"] == 0.56
    assert result["runs"] == [dict(pitch_mm=0.8, peak_joint_C=85.0)]
    assert all(src["summary"] == mesh["summary"] for src in result["sources"].values())
    with pytest.raises(ValueError, match="duplicate_field"):
        json.loads('{"x": 1, "x": 2}', object_pairs_hook=tool._unique)
