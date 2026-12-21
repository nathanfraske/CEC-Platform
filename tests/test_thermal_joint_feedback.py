"""End-to-end passive steady refinement, absolute temperatures and retained holds."""

import copy
import json
import numpy as np
import pytest
from scipy import sparse

import cec_thermal_feedback as coupled
import cec_thermal_joints as joint
from cec_thermal2d import OZ_M
from cec_toolkit import thermal_joints as tool, thermal_joint_feedback as review
from test_thermal_joint_checks import coupon, quiet


def test_distributed_unequal_ambients_matches_explicit_joint_matrix():
    pytest.importorskip("cvxopt")
    banks = joint._register({"J": joint.Mate("V", "A.1", "B.1")})
    loads = {"J": dict(current_A=3.0, Rhot_ohm=0.002, ga_W_K=0.4, gb_W_K=0.08)}
    blocks = []
    Y = []
    ambient = []
    watts = []
    for s, role, t, w, c, q in (
        ("a", "sink", 19, [0.1, 0.9], [0.2, 0.02], [4.0, 0.1]),
        ("b", "src", 33, [0.6, 0.4], [0.02, 0.2], [0.2, 0.3]),
    ):
        side = joint.Side(
            s,
            s * 64,
            banks,
            2,
            {"J": (np.arange(2), np.array(w))},
            {"J": dict(role=role, current_A=3.0)},
        )
        blocks.append(
            dict(side=side, ambient=t, A=sparse.diags(c), mask=np.ones(2, bool), rise=np.zeros(2))
        )
        Y.extend(loads["J"]["g" + s + "_W_K"] * np.array(w))
        ambient.extend([t] * 2)
        watts.append(np.array(q))
    solve = coupled._distributed_solver(blocks, loads, quiet)
    T = solve(watts, loads) + ambient
    # No elimination, one explicit fifth temperature for the joint.
    diag = [0.2, 0.02, 0.02, 0.2]
    M = np.diag(np.r_[np.array(diag) + Y, sum(Y)])
    M[-1, :4] = M[:4, -1] = -np.array(Y)
    rhs = np.r_[np.concatenate(watts) + np.array(diag) * ambient, 0.018]
    expected = np.linalg.solve(M, rhs)
    np.testing.assert_allclose(T, expected[:4], atol=1e-11)
    qa, qb, ledger = joint.evaluate(
        *[p["side"] for p in blocks], loads, T[:2], T[2:], distributed=True
    )
    row = ledger["contacts"]["J"]
    assert row["Tjoint_C"] == pytest.approx(expected[-1])
    np.testing.assert_allclose(np.r_[qa, qb], Y * (expected[-1] - T), atol=1e-12)
    assert qa[0] * qa[1] < 0 or qb[0] * qb[1] < 0
    assert abs(ledger["residual_W"]) < 1e-12


def assembled(tmp_path, monkeypatch, *, split=False):
    for dep in ("triangle", "cvxopt", "pyamg"):
        pytest.importorskip(dep)

    def bind(path, digest, model, H, register, side, *, component_power, scenario):
        row = joint._project(model, H, joint._register(register), side, digest, component_power)
        for bank in row.evidence.values():
            bank["current_A"] = joint._branch(scenario, bank)
        return row

    monkeypatch.setattr(joint, "bind_side", bind)
    studies = [coupon(tmp_path / s, s) for s in "ab"]
    for s in studies:
        # The original synthetic source coupon rounded its resin gap to
        # the micrometre. Set the exact face spacing in this volume fixture.
        m = s["model"]
        m["z"]["B.Cu"] = 0.000965 + OZ_M
    reg = {
        "p": joint.Mate("P", "a.1", "b.1"),
        "r": joint.Mate("R", "a.2", "b.2", a_layer="B.Cu", b_layer="B.Cu"),
    }
    loads = dict.fromkeys(reg, dict(current_A=1.0, Rhot_ohm=0.001, ga_W_K=0.01, gb_W_K=0.01))
    if split:
        import shapely as sh

        reg["r2"] = joint.Mate("R", "a.3", "b.3", a_layer="B.Cu", b_layer="B.Cu")
        loads["r"] = dict(loads["r"], current_A=0.5)
        loads["r2"] = dict(loads["r"], Rhot_ohm=0.002)
        for s in studies:
            side, model = s["side"], s["model"]
            lands = model["sheets"]["R"][0][3]
            x, y, r, t = lands[side + "R"].bounds
            lands[side + "R"] = sh.box(x, y, r, 1)
            lands[side + "X"] = sh.box(x, 1, r, t)
            pads = model["proof"]["R"]["selected_pads"]
            pads.append(dict(pads[0], pad="3", uuid=side + "X"))
            currents = s["scenario"]["src_sink_override"]["R"][pads[0]["side"] + "_branches_A"]
            currents[0]["amps"] = 0.5
            currents.append(dict(currents[0], pad_uuids=[side + "X"]))
    p = [tool._plate(s, reg, 0, quiet) for s in studies]
    raw = tool._solve(p, loads)
    return studies, p, raw, dict(loads=loads)


def test_parallel_fitted_lands_redistribute_with_feedback_and_open(tmp_path, monkeypatch):
    studies, parents, raw, profile = assembled(tmp_path, monkeypatch, split=True)
    loads = profile["loads"]
    plates = [review.volume.plate(s, p, 2, [[5, 1]], quiet) for s, p in zip(studies, parents)]
    plates[1]["ambient"] += 8
    case = coupled.iterate(plates, loads, quiet, distributed=True)
    A = case["nets"]["R"]["currents_A"]
    assert 0.5 < A["r"] < 2 / 3 and sum(A.values()) == pytest.approx(1)
    assert abs(case["iterations"][0]["currents_A"]["r"] - A["r"]) > 1e-7
    assert case["nets"]["R"]["closed_loop_spread_mV"] < 1e-8
    assert case["ledger"]["contacts"]["r"]["a"]["prescribed_A"] == 0.5
    assert case["boards"]["a"]["joint_W"] > 0 > case["boards"]["b"]["joint_W"]
    opened = coupled.iterate(plates, loads, quiet, distributed=True, opened=["r"])
    assert opened["nets"]["R"]["currents_A"] == {"r": 0, "r2": 1}
    assert opened["ledger"]["contacts"]["r"]["loss_W"] == 0
    assert abs(opened["ledger"]["contacts"]["r"]["qa_W"]) > 0
    assert opened["ledger"]["loss_W"] == pytest.approx(0.003)
    assert loads["r"]["current_A"] == 0.5
    assert raw["ledger"]["contacts"]["r"]["current_A"] == 0.5


@pytest.mark.parametrize("failure", [False, True])
def test_fitted_local_feedback_is_global_and_retains_prior_results(tmp_path, monkeypatch, failure):
    studies, parents, raw, profile = assembled(tmp_path, monkeypatch)
    saved = copy.deepcopy(raw)
    original = [p["solution"].copy() for p in parents]
    make = review.volume.plate

    def plate(study, parent, factor, points, log, **kwargs):
        if failure and factor == 3:
            raise ValueError("unresolved_rim")
        return make(study, parent, factor, points, log, **kwargs)

    monkeypatch.setattr(review.volume, "plate", plate)
    report = {}
    studies[0]["mesh"]["source_mode"].update(rise_limit_K=0.1, max_copper_W={"P": 1e-9})
    review.review(report, studies, parents, raw, profile, quiet, quiet, quiet)
    assert report["complete"] is (not failure), report["failures"]
    assert [row["factor"] for row in report["levels"]] == ([1, 2, 4] if failure else [1, 2, 3, 4])
    if failure:
        assert report["failures"] == [dict(stage="fitted_3", reason="ValueError: unresolved_rim")]
        assert "unassessed:fitted_3" in report["findings"]
    assert report["passive_sheet"]["boards"]["a"]["rise_K"] == pytest.approx(
        raw["boards"]["a"]["rise_K"], abs=0.001
    )
    assert "fitted_4:rise_limit_exceeded" in report["limit_findings"]["a"]
    assert "fitted_2:max_copper_W:P" in report["limit_findings"]["a"]
    assert not report["qualified"] and not report["release_authority"]
    for name in "ab":
        before = report["levels"][-1]["boards"][name]["mesh"]
        after = report["gap_control"]["boards"][name]["mesh"]
        depth = report["depth_control"]["boards"][name]["mesh"]
        assert depth["gap_nodes"] == 2 * before["gap_nodes"]
        assert after["gap_sections"] == before["gap_sections"]
        assert depth["metal_nodes"] == before["metal_nodes"]
        assert (
            after["gap_nodes"] > before["gap_nodes"]
            and after["metal_nodes"] == before["metal_nodes"]
        )
        assert (
            "local_element_count_not_increased"
            not in report["gap_control"]["boards"][name]["changes"]
        )
    assert raw == saved
    for a, p in zip(original, parents):
        np.testing.assert_array_equal(p["solution"], a)
    for level in report["levels"]:
        assert level["iterations"][-1]["update_K"] <= 0.0001
        assert level["final_current_correction_A"] < 1e-6
        assert level["final_power_correction_l1_W"] < 1e-8
        assert abs(level["combined_residual_W"]) < 1e-8
        assert level["ledger"]["loss_W"] == pytest.approx(0.002)
        assert level["ledger"]["foot_model"] == "distributed"
        assert level["ledger"]["branch_basis"] == "solved_passive"
        for side in "ab":
            b = level["boards"][side]
            assert b["mesh"]["local_prisms"] > 0
            assert b["fields"]["P"]["through_foil_W"] > 0
            assert abs(sum(b["copper_bins_W"].values()) - sum(b["copper_W"].values())) < 1e-10
    assert (
        report["levels"][-1]["boards"]["b"]["mesh"]["local_prisms"]
        > report["levels"][0]["boards"]["b"]["mesh"]["local_prisms"]
    )
    json.dumps(report, allow_nan=False)


def test_invalid_input_or_failed_final_replay_cannot_claim_convergence(tmp_path, monkeypatch):
    studies, p, raw, profile = assembled(tmp_path, monkeypatch)
    first = coupled.electrical

    def wrong(*args):
        currents, checks, watts, fields = first(*args)
        # Corrupt the closing update only, after the convergence history.
        if calls[0] == expected:
            watts[0][0] += 1
        calls[0] += 1
        return currents, checks, watts, fields

    runs = coupled.iterate(p, profile["loads"], quiet, distributed=False)
    calls = [0]
    expected = len(runs["iterations"])
    monkeypatch.setattr(coupled, "electrical", wrong)
    with pytest.raises(ValueError, match="final_state_mismatch"):
        coupled.iterate(p, profile["loads"], quiet, distributed=False)
    with pytest.raises(ValueError, match="all_contacts_open"):
        coupled.iterate(p, profile["loads"], quiet, distributed=False, opened=["p"])


@pytest.mark.parametrize("bad", ["x", ["y"], ["x", "x"], [None], {}, 1])
def test_missing_or_duplicate_open_controls_rejected(bad):
    obj = dict(
        format="cec.thermal-joints.v1",
        mode="a",
        board_sha256={"a": "a", "b": "b"},
        register={"x": dict(net="V", a="A.1", b="B.1")},
        loads={"x": {}},
        passive_open_contacts=bad,
    )
    with pytest.raises(ValueError, match="joint_passive_open_set"):
        tool._inputs(obj)


@pytest.mark.parametrize("distributed", [False, True])
def test_measured_curve_changes_temperature_current_and_contact_work(
    tmp_path, monkeypatch, distributed
):
    studies, parents, raw, profile = assembled(tmp_path, monkeypatch, split=True)
    loads = profile["loads"]
    curves = {
        "r": dict(
            source="synthetic R(T) calibration fixture",
            points_C_ohm=[[20, 0.001], [40, 0.0015], [130, 0.0012]],
        )
    }
    ref = coupled.iterate(parents, loads, quiet, distributed=distributed)
    trial = coupled.iterate(parents, loads, quiet, distributed=distributed, curves=curves)
    c = trial["ledger"]["contacts"]["r"]
    r = np.interp(c["Tjoint_C"], [20, 40, 130], [0.001, 0.0015, 0.0012])
    assert c["Rhot_ohm"] == pytest.approx(r, rel=1e-8)
    assert c["current_A"] < ref["ledger"]["contacts"]["r"]["current_A"]
    assert c["loss_W"] == pytest.approx(r * c["current_A"] ** 2)
    assert abs(trial["combined_residual_W"]) < 1e-7
    assert loads["r"]["Rhot_ohm"] == 0.001
    curves["r"]["points_C_ohm"] = [[130, 0.001], [140, 0.002]]
    with pytest.raises(ValueError, match="curve_extrapolation"):
        coupled.iterate(parents, loads, quiet, distributed=distributed, curves=curves)


@pytest.mark.parametrize(
    "spec",
    [
        [],
        {},
        dict(source=" ", points_C_ohm=[[0, 1], [1, 2]]),
        *[
            dict(source="test", points_C_ohm=p)
            for p in (
                [[20, 1]],
                [[0, 1], [0, 2]],
                [[1, 1], [0, 1]],
                [[0, -1], [1, 1]],
                [[0, 1], [1, float("inf")]],
                [[0, 1], [True, 1]],
                [[3, 1, 2], [4, 1]],
                [[0, 0], [1, 2]],
            )
        ],
    ],
)
def test_reject_untraceable_or_malformed_temperature_data(spec):
    from cec_thermal_passive import validate_curves

    with pytest.raises(ValueError):
        validate_curves({"r": spec}, {"r": {}})
