"""Independent, fully connected circuit controls for the interface reduction."""

import copy
from itertools import permutations

import numpy as np
import pytest
from scipy import sparse

from cec_thermal_passive import share, responses


def _network(keys, side, currents, role, order):
    # Different external path resistance at each end of a nominal branch.
    # Two electrodes have finite extent and overlapping FEM node support.
    edges = [(0, 1, 2), (0, 2, 4), (0, 3, 0.5), (1, 2, 1.7), (2, 3, 3.1)]
    A = np.zeros((4, 4))
    for a, b, r in edges:
        e = np.eye(4)[a] - np.eye(4)[b]
        A += np.outer(e, e) * (1000 / r) * (1 if side == "a" else 1.7)
    D = np.array([[0.0, 0, 0], [0.8, 0.1, 0], [0.2, 0.9, 0], [0, 0, 1]])
    if side == "b":
        D = D[:, [1, 2, 0]]
    m, rows = {}, []
    for k in order:
        i = keys.index(k)
        nodes = np.flatnonzero(D[:, i])
        amps = currents[i]
        rows.append((dict(pad_uuids=[k + side], amps=amps), nodes, D[nodes, i]))
        m[k] = dict(pad_ids=[k + side], net="P", role=role, current_A=amps)
    sign = 1 if role == "src" else -1
    rhs = sign * (D @ currents - np.array([sum(currents), 0, 0, 0]))
    return (sparse.csr_matrix(A), (rhs, {role: rows}), m), D


@pytest.mark.parametrize("opened", [(), ("c",), ("b", "a")])
@pytest.mark.parametrize("reverse", [False, True])
def test_passive_reduction_matches_explicit_interconnected_nodes(opened, reverse):
    keys = list("abc")
    initial = [0.7, 2.3, 1.0]
    R = np.array([0.0007, 0.002, 0.004])
    loads = {k: dict(current_A=i, Rhot_ohm=r) for k, i, r in zip(keys, initial, R)}
    a, D = _network(keys, "a", initial, "src" if reverse else "sink", "bca")
    b, E = _network(keys, "b", initial, "sink" if reverse else "src", "cab")
    Y = np.vstack([D, -E])
    G = np.array([0 if k in opened else 1 / r for k, r in zip(keys, R)])
    H = sparse.block_diag((a[0], b[0])).toarray() + (Y * G) @ Y.T
    q = (1 - 2 * reverse) * np.array([4, 0, 0, 0, -4, 0, 0, 0])
    target = np.r_[0, np.linalg.solve(H[1:, 1:], q[1:])]
    passive = (1 - 2 * reverse) * G * (Y.T @ target)
    for order in permutations(keys):
        solved, ledger = share(list(order), loads, [a, b], opened=opened)
        np.testing.assert_allclose([ledger["currents_A"][k] for k in keys], passive, atol=1e-11)
        assert ledger["external_W"] == pytest.approx(q @ target, abs=1e-12)
        assert ledger["contact_W"] == pytest.approx((passive**2) @ R, abs=1e-12)
        assert abs(ledger["residual_W"]) < 1e-12 and ledger["closed_loop_spread_mV"] < 1e-10
        for i, (v, bc) in enumerate(solved):
            np.testing.assert_allclose(
                v - v[0], target[4 * i : 4 * i + 4] - target[4 * i], atol=1e-11
            )
            role = next(iter(bc[1]))
            for item, _, _ in bc[1][role]:
                assert item["amps"] == pytest.approx(ledger["currents_A"][item["pad_uuids"][0][0]])
        np.testing.assert_array_equal(
            a[1][0], (1 - 2 * reverse) * (np.array([4, 0, 0, 0]) - D @ initial)
        )


def test_sharing_is_independent_of_prescribed_start_and_respects_ideal_short():
    def solve(initial):
        keys = list("abc")
        loads = {
            k: dict(current_A=i, Rhot_ohm=r) for k, i, r in zip(keys, initial, [0, 0.0005, 0.0008])
        }
        a, _ = _network(keys, "a", initial, "sink", "abc")
        b, _ = _network(keys, "b", initial, "src", "cba")
        return share(keys, loads, [a, b])[1]["currents_A"]

    assert solve([1, 1, 1]) == pytest.approx(solve([0.02, 0.01, 2.97]), abs=1e-12)


@pytest.mark.parametrize(
    "failure",
    [
        "open",
        "duplicated",
        "opposing",
        "wrong_net",
        "wrong_bank",
        "wrong_amps",
        "nonfinite",
        "negative",
        "nonphysical",
        "weight",
        "kcl",
    ],
)
def test_malformed_or_unphysical_electrode_never_inferred(failure):
    keys = list("abc")
    loads = {k: dict(current_A=1, Rhot_ohm=0.001) for k in keys}
    a, _ = _network(keys, "a", [1] * 3, "src", "abc")
    b, _ = _network(keys, "b", [1] * 3, "sink", "abc")
    if failure == "duplicated":
        keys[1] = "a"
    if failure == "opposing":
        b = copy.deepcopy(a)
    if failure == "wrong_net":
        a[2]["a"]["net"] = "R"
    if failure == "wrong_bank":
        a[2]["a"]["pad_ids"] = ["missing"]
    if failure == "wrong_amps":
        a[2]["a"]["current_A"] = 1.5
    if failure == "nonfinite":
        loads["a"]["Rhot_ohm"] = float("inf")
    if failure == "negative":
        loads["a"]["Rhot_ohm"] = -1
    if failure == "nonphysical":
        b[0].data[0] = np.nan
    if failure == "weight":
        a[1][1]["src"][0][2][0] += 0.3
    if failure == "kcl":
        a[1][0][0] += 0.2
    with pytest.raises(ValueError, match="passive"):
        share(keys, loads, [a, b], opened=keys if failure == "open" else ())


def test_reversing_contact_is_never_silently_clipped():
    keys = list("abc")
    loads = {k: dict(current_A=1, Rhot_ohm=0.000001) for k in keys}
    a, _ = _network(keys, "a", [1] * 3, "src", "abc")
    b, _ = _network(keys, "b", [1] * 3, "sink", "abc")
    # A counter-driving external excitation can invalidate the bank's role.
    a[1][0][:] += [0.0, 100.0, -100.0, 0.0]
    with pytest.raises(ValueError, match="passive_reverse"):
        share(keys, loads, [a, b])
    with pytest.raises(ValueError, match="current_balance"):
        responses(a[0], np.ones((4, 1)))
