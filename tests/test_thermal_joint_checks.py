"""Independent-origin coupling, signed boundary and false-convergence controls."""

import hashlib
import json
from types import SimpleNamespace

import numpy as np
import pytest
import shapely as sh

import cec_thermal_joints as joints
import cec_thermal_layered as heat
from cec_toolkit import thermal_joint_checks as checks
from cec_toolkit import thermal_joints as tool
from test_thermal_phase import uniform


def quiet(*args):
    pass


def test_independent_offsets_defeat_matched_phase_cancellation():
    assert len(set(checks.PAIRS)) == 16
    raw = dict(rise_K=10.0, peak_layer="F", peak_mm=[0, 0])
    rows = [
        dict(raw, offset_cells=a, pair_offsets=(a, b), rise_K=10 + 4 * (a[0] - b[0]))
        for a, b in checks.PAIRS
    ]
    result = checks._phase_checks(raw, rows, [], [0.25] * 2)
    assert result["complete"] and result["spread_K"] == 4
    assert all(row["rise_K"] == 10 for row in result["cases"])
    assert result["worst_rise_K"] == 12
    assert result["findings"] == ["grid_phase_temperature_change"]
    for failed in (rows[:-1], rows[:-1] + [rows[0]], rows[1:]):
        incomplete = checks._phase_checks(raw, failed, [], [0.25] * 2)
        assert not incomplete["complete"]
        assert "grid_phase_unassessed" in incomplete["findings"]
    assert not checks._phase_checks(raw, rows, [{"reason": "bad replay"}], [0.25] * 2)["complete"]


def test_same_net_passive_loop_is_gauge_invariant_and_orientation_sensitive():
    def compare(a, b, role):
        boards = {}
        points = {}
        for name, vals, direction in (
            ("a", a, role),
            ("b", b, "src" if role == "sink" else "sink"),
        ):
            banks = [dict(pad_uuids=[name + str(i)], mean_mV=v, amps=2) for i, v in enumerate(vals)]
            boards[name] = dict(bank_potentials={"R": {direction: banks}})
            for i, r in enumerate(banks):
                points.setdefault(str(i), dict(net="R", contact_drop_mV=2 * (i + 1), current_A=2))[
                    name
                ] = dict(role=direction, pad_ids=r["pad_uuids"])
        return checks.sharing(boards, dict(contacts=points))["nets"]["R"]

    assert compare([2, 4], [0, 0], "sink")["spread_mV"] == 0
    assert compare([102, 104], [-70, -70], "sink")["spread_mV"] == 0
    assert compare([2, 4], [0, 0], "src")["spread_mV"] == 4
    assert compare([0, 0], [2, 4.5], "src")["spread_mV"] == 0.5
    assert compare([0], [2], "src")["spread_mV"] is None


def test_half_cell_outer_centers_keep_full_interior_strips_without_bridging_a_slot():
    box = sh.box(0, 0, 4, 4)
    w = (np.array([-0.5, -0.5]), (1, 1), (0, 0), (5, 5))
    g = heat.Grid(box, ["L"], 1, window=w, clip_outline=True)
    assert g.point(0) == [0, 0]
    slot = box.difference(sh.box(1.95, -1, 2.05, 5))
    faces, frac = heat.strips(slot, g.frame, g.step, g.dims, 20, 0, exterior=(0, 4))
    np.testing.assert_allclose(faces[2], [1, 0, 0, 1, 0])
    assert frac.sum() == pytest.approx(slot.area)
    with pytest.raises(ValueError, match="truncates_domain"):
        heat.Grid(box, ["L"], 1, window=(*w[:3], (4, 5)), clip_outline=True)
    with pytest.raises(ValueError, match="bounds_changed"):
        heat.Grid(box, ["L"], 1, window=w)


@pytest.mark.parametrize("sign", [-1, 1])
def test_edge_refinement_counts_signed_partial_land_once(sign):
    pytest.importorskip("cvxopt")
    m, foils, sources, scenario, g, field, power, losses, _, frac = uniform()
    # Move the hottest point to a corner. A full-board diffuse contact
    # exchanges ±25% of the heat. The exact solution remains 7 K.
    field[:] = 7
    field[0, 0, 0] += 1e-12
    q = sign * 0.25 * power.sum()
    scenario["component_power"]["L"] -= q
    shape = sources["L"]
    side = SimpleNamespace(
        total=g.total, lands={"x": shape}, weights={"x": (np.arange(g.n), np.full(g.n, 1 / g.n))}
    )
    plate = dict(
        grid=g,
        mask=np.ones(g.total, bool),
        solution=field.ravel(),
        ambient=30,
        side=side,
        exchange=np.r_[np.full(g.n, q / g.n), np.zeros(g.n)],
        losses=losses,
    )
    study = dict(
        side="a",
        scenario=scenario,
        sources=sources,
        model=m,
        foils=foils,
        mesh=dict(top_fraction=frac),
    )
    ledger = dict(contacts={"x": {"qa_W": q}})
    r = checks._local(study, plate, ledger, 30, quiet)
    assert r["complete"] and r["clipped_to_outline"], r
    for level in r["levels"]:
        assert len(level["cases"]) == 4
        for c in level["cases"]:
            assert c["rise_K"] == pytest.approx(7.0, abs=1e-8)
            assert abs(c["energy"]["residual_W"]) < 1e-10
            assert 0 < c["energy"]["input_W"] < power.sum()
    assert len(scenario["component_power"]) == len(sources) == 1
    plate["exchange"] *= -1
    with pytest.raises(ValueError, match="local_exchange"):
        checks._local(study, plate, ledger, 30, quiet)


def coupon(folder, side):
    # Two independent 10 x 2 mm copper strips, one per foil. One return
    # and one supply in each board, with the mating lands on opposite ends.
    board = sh.box(0, 0, 10, 2)
    layers = ["F.Cu", "B.Cu"]
    m = dict(
        domain=board,
        holes=[],
        oz=dict.fromkeys(layers, 1),
        z=dict(zip(layers, [0, 0.001])),
        gaps={tuple(layers): 0.965},
        sheets={},
        proof={},
    )
    scenario = dict(ambient=25, h_eff=40, t_plating_um=18, net_currents={}, src_sink_override={})
    for i, net in enumerate(("P", "R")):
        uid = side + net
        role = "sink" if (side == "a") == (net == "P") else "src"
        other = "src" if role == "sink" else "sink"
        left, right = sh.box(0, 0, 1, 2), sh.box(9, 0, 10, 2)
        lands = {uid: right, "ext" + net: left} if side == "a" else {uid: left, "ext" + net: right}
        m["sheets"][net] = [(layers[i], board, {}, lands)]
        m["proof"][net] = dict(
            selected_pads=[dict(ref=side, pad=str(i + 1), uuid=uid, layer=layers[i], side=role)]
        )
        scenario["net_currents"][net] = 1.0
        scenario["src_sink_override"][net] = {
            role + "_branches_A": [
                dict(refs=[side], pad_uuids=[uid], layers=[layers[i]], amps=1.0)
            ],
            other + "_branches_A": [
                dict(refs=["Port"], pad_uuids=["ext" + net], layers=[layers[i]], amps=1.0)
            ],
        }
    foils = dict.fromkeys(layers, board)
    row, field, watts = heat.coupled(m, foils, {}, scenario, 0.8, quiet, thermal_backend="direct")
    folder.mkdir()
    identity = side * 64
    file = folder / "fields-0.npz"
    np.savez(
        file,
        rise_K=field,
        applied_W=watts,
        board_sha256=identity,
        layers=layers,
        spacing_mm=row["spacing_mm"],
        origin_mm=row["origin_mm"],
    )
    row["maps"] = dict(file=file.name, sha256=hashlib.sha256(file.read_bytes()).hexdigest())
    mesh = dict(
        source_mode=dict(id="M", rise_limit_K=70),
        requested_grids_mm=[0.8],
        runs=[row],
        contact_model="area",
        plating_um=18,
        top_fraction=0.5,
        combined_h=40,
    )
    return dict(
        folder=folder,
        mesh=mesh,
        side=side,
        identity=identity,
        scenario=scenario,
        model=m,
        foils=foils,
        sources={},
        design={},
        path=None,
    )


def test_paired_electrothermal_all_16_origins_and_both_peak_windows(monkeypatch, tmp_path):
    for dep in ("triangle", "cvxopt", "pyamg"):
        pytest.importorskip(dep)

    def bind(path, digest, model, H, register, side, *, component_power, scenario):
        # Only the native PCB loader is substituted. Mesh, ledger, mapping,
        # operator, paired iteration and all sensitivity checks are real.
        result = joints._project(
            model, H, joints._register(register), side, digest, component_power
        )
        for bank in result.evidence.values():
            bank["current_A"] = joints._branch(scenario, bank)
        return result

    monkeypatch.setattr(joints, "bind_side", bind)
    studies = [coupon(tmp_path / s, s) for s in "ab"]
    register = {
        "p": joints.Mate("P", "a.1", "b.1"),
        "r": joints.Mate("R", "a.2", "b.2", a_layer="B.Cu", b_layer="B.Cu"),
    }
    loads = dict.fromkeys(register, dict(current_A=1, Rhot_ohm=0.001, ga_W_K=0.01, gb_W_K=0.01))
    plates = [tool._plate(s, register, 0, quiet) for s in studies]
    r = tool._solve(plates, loads)
    r["pitch_mm"] = 0.8
    raw = {name: row["rise_K"] for name, row in r["boards"].items()}
    checks.review(r, plates, studies, register, loads, 0, quiet, quiet)
    assert checks.joint_summary([r])["phase_complete"]
    assert len(r["joint_phases"]) == 16
    for case in r["joint_phases"]:
        assert case["ledger"]["loss_W"] == pytest.approx(0.002)
        assert abs(case["combined_residual_W"]) < 1e-8
        assert not case["iterations"][-1]["frozen"]
    for s in studies:
        b = r["boards"][s["side"]]
        assert b["rise_K"] == raw[s["side"]]
        assert b["phase_review"]["cases"][0]["replay_error_K"] < 1e-6
        assert "lateral_copper" in b["fields"]["P"]
        assert all(
            "lateral_copper" in c["fields"]["R"] for c in b["phase_review"]["independent_cases"]
        )
        assert b["local_refinement"]["complete"], b["local_refinement"]
        checks_s = checks.summary(s, [r])
        assert len(checks_s["phase_grid_checks"]) == 16
        assert checks_s["within_pitch_checks"][0]["comparisons"] == 136
        assert (
            not checks_s["grid_sensitivity_passed"]
            and "all_requested_grids_and_at_least_three_required" in checks_s["unassessed_limits"]
        )
    # A limit breach exclusively in the last independent offset must survive.
    r["boards"]["a"]["phase_review"]["independent_cases"][-1]["rise_K"] = 99
    r["boards"]["a"]["phase_review"]["independent_cases"][-1]["copper_bins_W"] = {"8,8": 0.02}
    assert "within_pitch:regional_loss_changed" in checks.summary(studies[0], [r])["grid_errors"]
    assert "paired_phase:rise_limit_exceeded" in checks.summary(studies[0], [r])["limit_findings"]
    json.dumps(r, allow_nan=False)


def test_bad_zero_replay_and_failed_crossed_shift_preserve_other_peaks(monkeypatch):
    raw = dict(rise_K=8, peak_layer="F", peak_mm=[1, 1])
    result = dict(boards={s: raw.copy() for s in "ab"}, ledger={"contacts": {}}, pitch_mm=0.8)
    plates = [
        dict(side=SimpleNamespace(name=s), grid=SimpleNamespace(step=[0.8] * 2)) for s in "ab"
    ]
    studies = [dict(mesh={"runs": [{}, {}]}) for _ in "ab"]

    def trial(studies, plates, register, loads, index, pair, log):
        if pair == checks.PAIRS[7]:
            raise ValueError("missing_rim_witness")
        return dict(
            boards={
                s: dict(
                    raw,
                    pair_offsets=pair,
                    offset_cells=off,
                    replay_error_K=0.2,
                    replay_power_error_W=0.0,
                    rise_K=30 if pair == checks.PAIRS[-1] else 8,
                )
                for s, off in zip("ab", pair)
            }
        )

    monkeypatch.setattr(checks, "_challenge", trial)
    checks.review(result, plates, studies, {}, {}, 0, quiet, quiet)
    for board in result["boards"].values():
        phase = board["phase_review"]
        assert not phase["complete"] and phase["worst_rise_K"] == 30
        assert board["rise_K"] == 8
        assert "grid_phase_unassessed" in phase["findings"]
        assert len(phase["independent_cases"]) == 11
        assert "replay_mismatch" in phase["failures"][0]["reason"]
        assert "missing_rim_witness" in phase["failures"][1]["reason"]
