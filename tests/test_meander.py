"""Regression of same-net geometry, physical direction and loaded fold timing."""

import math
from pathlib import Path
import sys

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from cec_meander import assess, reserve_guard, _transient  # noqa: E402


def span(a, b, layer="In2.Cu"):
    mm = math.dist(a, b)
    return dict(a=a, b=b, uid=str(a), mm=mm, width=0.125, layer=layer, ps=mm * 6.7)


def hairpin(gap=0.105):
    y = gap + 0.125
    return [
        span((0, 0), (2, 0)),
        dict(
            span((2, 0), (2, y)),
            mid=(2 + y / 2, y / 2),
            mm=math.pi * y / 2,
            ps=math.pi * y / 2 * 6.7,
        ),
        span((2, y), (0, y)),
    ]


def test_fold_screen_separates_via_transfer_and_neighbours():
    p = hairpin(0.025)
    result = assess(p, {})
    assert result["status"] == "review" and result["gap_review_indices"]
    g = result["folds"][0]
    assert g["primitive_gap_mm"] == pytest.approx(0.025)
    assert g["parallel_mm"] == pytest.approx(2.0)
    assert g["direction"] == "counter"
    assert assess([p[0], dict(p[2], layer="In4.Cu")], {})["folds"] == []
    assert not assess([span((0, 0), (1, 0)), span((1, 0), (4, 0))], {})["folds"]
    assert not assess(hairpin(0.7), {})["folds"]
    assert (
        assess([p[0], p[1], dict(p[2], a=p[2]["b"], b=p[2]["a"])], {})["folds"][0]["direction"]
        == "co"
    )


def test_matched_ladder_delay_and_nonpassive_rejection():
    from scipy.sparse import diags

    n = 120
    c = diags([0.125] + [0.25] * (n - 1) + [0.125])
    inductance = diags(np.full(n, 0.25))
    t, _, err = _transient(c, inductance, 0.5, [50.0, 150.0], 30.0)
    assert np.allclose(t, [30, 30], atol=0.01)
    assert err < 1e-10
    with pytest.raises(ValueError):
        _transient(c, -inductance, 0.5, [50.0], 30.0)


def test_field_hairpin_reversal_and_convergence():
    policy = dict(
        sections={"In2.Cu": dict(below=[[0.10, 4.1]], above=[[0.10, 4.1]], copper_mm=0.015)},
        termination_ohm=40,
        rise_ps=[50, 100],
    )
    p = hairpin()
    result = assess(p, policy)
    assert result["status"] == "sensitivity"
    assert result["shift_ps"][0] < 0
    assert result["fine"]["linear_solve_probe_max_residual"] < 1e-10
    flipped = [dict(s, a=s["b"], b=s["a"]) for s in reversed(p)]
    assert assess(flipped, policy)["shift_ps"] == pytest.approx(result["shift_ps"], abs=0.002)
    held = assess(p, dict(policy, mesh_tolerance_ps=1e-9))
    assert held["status"] == "review" and "erosion_ps" not in held
    assert assess(p, dict(policy, sections={"B.Cu": {}}))["status"] == "review"


def test_no_double_timing_credit_for_data_and_reference():
    def leg(name, v):
        return dict(net=name, self_coupling=dict(status="sensitivity", erosion_ps=v, folds=[{}]))

    channels = {
        "S": dict(legs=[leg("P", 1.0), leg("N", 2.0)], p_minus_n_ps=[-1.0, 0.0, 1.0]),
        "D": dict(legs=[leg("D", 4)]),
    }
    rows = [dict(group="g", member="D", reference="S", window_ps=[-6, 6], offset_ps=[-1, 0, 1])]
    p = dict(channels={"S": dict(pair_skew_ps=3.5)})
    guard = reserve_guard(channels, rows, p)
    assert guard["comparisons"][0]["remaining_ps"] == -0.5
    assert guard["pairs"][0]["remaining_ps"] == -0.5
    channels["S"]["legs"][0]["self_coupling"] = {"status": "review"}
    guard = reserve_guard(channels, rows, p)
    assert guard["unresolved_nets"] == ["P"]
    assert guard["comparisons"][0]["remaining_ps"] is None


def test_coarse_miss_cannot_supply_zero_charge(monkeypatch):
    import cec_meander as m

    original = m.overlaps
    count = 0

    def dropped(*args):
        nonlocal count
        count += 1
        return [] if count == 1 else original(*args)

    monkeypatch.setattr(m, "overlaps", dropped)
    q = m.assess(hairpin(), {})
    assert q["status"] == "review" and q["reason"] == "fold_coverage_disagreement"
    assert q["folds"] and "erosion_ps" not in q


def test_opposing_arc_samples_cannot_multiply_length():
    import cec_meander as m

    # Two adjoining quarter turns. Many tangent combinations at opposite
    # stations share the same bisector, but each face only has its own length.
    r = 0.2
    a = dict(span((-r, 0), (0, r)), mid=(-r / 2**0.5, r / 2**0.5), mm=math.pi * r / 2)
    b = dict(span((0, r), (r, 0)), mid=(r / 2**0.5, r / 2**0.5), mm=math.pi * r / 2)
    cells = m.mesh([a, b], 0.004)
    links = m.overlaps([a, b], cells, 3.0, 15.0)
    assert links
    charges = np.zeros(len(cells))
    for i, j, _, _, dx in links:
        charges[[i, j]] += dx
    assert np.all(charges <= cells[:, 5] + 1e-12)


def test_neighbours_on_both_sides_require_review():
    p = hairpin()
    p.extend([span((0, 0.23), (0, 0.46)), span((0, 0.46), (2, 0.46))])
    field = {"In2.Cu": dict(below=[[0.1, 4.1]], above=[[0.1, 4.1]], copper_mm=0.015)}
    row = assess(p, dict(sections=field, rise_ps=[100]))
    assert row["fine"]["multineighbor_screen"]
    channel = {"D": dict(legs=[dict(net="D", self_coupling=row)])}
    guard = reserve_guard(channel, [], {})
    assert guard["review_required"] and guard["multiple_neighbor_review"] == ["D"]


def test_joint_field_window_converges_with_passive_coupling():
    from cec_hf_channel import Section
    from cec_meander import comb_transient

    section = Section(((0.1, 4.1),), ((0.1, 4.1),), 0.015)
    spans = [(0, 0.16), (0.303, 0.463), (0.606, 0.766)]
    rows = [
        comb_transient(section, spans, 1.97, [0.47, 0.47], 40, [100], h, 0.05, 0.6)
        for h in [0.012, 0.006]
    ]
    assert rows[1]["shift_ps"][0] < 0
    assert abs(rows[1]["shift_ps"][0] - rows[0]["shift_ps"][0]) < 0.1
    for key in ["maxwell_pF_m", "external_nH_m"]:
        assert np.all(np.linalg.eigvalsh(rows[1][key]) > 0)
    assert rows[1]["maxwell_pF_m"][0][1] < 0 < rows[1]["external_nH_m"][0][1]
