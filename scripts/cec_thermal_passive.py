"""Passive parallel mates between two drilled conductors.

All external electrode loads are fixed. The unknowns are transfer currents
with zero sum on each registered net. Electrode voltage measurement is the
transpose of current injection, including for a bank of unequal pads.
"""

import math
from dataclasses import replace
from types import MappingProxyType

import numpy as np
from scipy import sparse
from scipy.sparse.linalg import splu

from cec_thermal_joints import _check, _number


def validate_curves(curves, loads):
    """Tables for the assembled contact only. No inferred copper temperature law."""
    _check(isinstance(curves, dict) and curves.keys() <= loads.keys(), "passive_curve_set")
    for key, spec in curves.items():
        _check(
            isinstance(spec, dict)
            and set(spec) == {"source", "points_C_ohm"}
            and isinstance(spec["source"], str)
            and spec["source"].strip()
            and isinstance(spec["points_C_ohm"], list)
            and 2 <= len(spec["points_C_ohm"]) <= 256,
            "passive_curve_format:" + key,
        )
        previous = -math.inf
        for point in spec["points_C_ohm"]:
            _check(isinstance(point, list) and len(point) == 2, "passive_curve_point:" + key)
            temp, resistance = [_number(x, key) for x in point]
            _check(
                temp >= -273.15 and temp > previous and resistance > 0, "passive_curve_range:" + key
            )
            previous = temp


def at_temperature(loads, curves, ledger):
    updated = dict(loads)
    change = 0.0
    for key, spec in curves.items():
        temp = ledger["contacts"][key]["Tjoint_C"]
        x, y = zip(*spec["points_C_ohm"])
        _check(x[0] <= temp <= x[-1], "passive_curve_extrapolation:" + key)
        r = float(np.interp(temp, x, y))
        change = max(change, abs(loads[key]["Rhot_ohm"] - r) / r)
        updated[key] = dict(loads[key], Rhot_ohm=r)
    return updated, change


def responses(A, rhs):
    """Ground one node and reuse the factor for all differential excitations."""
    _check(A.shape == (len(rhs),) * 2 and np.isfinite(A.data).all(), "passive_matrix")
    _check(
        np.isfinite(rhs).all() and np.allclose(rhs.sum(axis=0), 0, atol=1e-9),
        "passive_current_balance",
    )
    ref = int(np.argmax(abs(rhs[:, 0])))
    free = np.arange(len(rhs)) != ref
    b = rhs[free]
    reduced = A[free][:, free]
    out = np.zeros_like(rhs, dtype=float)
    if len(b) < 5000:
        out[free] = splu(reduced.tocsc(), permc_spec="MMD_AT_PLUS_A").solve(b)
    else:
        import cvxopt as cv
        from cvxopt import cholmod

        lower = sparse.tril(reduced, format="coo")
        a = cv.spmatrix(
            lower.data, lower.row.astype(np.int64), lower.col.astype(np.int64), reduced.shape
        )
        F = cholmod.symbolic(a)
        cholmod.numeric(a, F)
        x = cv.matrix(b)
        cholmod.solve(F, x)
        out[free] = np.asarray(x)
    err = np.linalg.norm(A @ out - rhs, axis=0)
    _check(np.all(err <= 1e-6 * np.linalg.norm(rhs, axis=0)), "passive_basis_kcl")
    return out


def _ports(keys, evidence, banks, n, initial):
    role = evidence[keys[0]]["role"]
    signs = {"src": 1, "sink": -1}
    rows = banks[role]
    _check(len(rows) == len(keys), "passive_unmapped_bank")
    matches = {}
    i, j, w = [], [], []
    for col, key in enumerate(keys):
        row = evidence[key]
        hit = [r for r, (m, _, _) in enumerate(rows) if sorted(m["pad_uuids"]) == row["pad_ids"]]
        _check(
            row["role"] == role and len(hit) == 1 and hit[0] not in matches,
            "passive_electrode:" + key,
        )
        meta, ids, weights = rows[hit[0]]
        _check(
            math.isclose(initial[col], meta["amps"], rel_tol=1e-10)
            and math.isclose(initial[col], row["current_A"], rel_tol=1e-10)
            and math.isclose(float(weights.sum()), 1, rel_tol=1e-10),
            "passive_current_identity:" + key,
        )
        matches[hit[0]] = col
        i.append(ids)
        j.append(np.full(len(ids), col))
        w.append(signs[role] * weights)
    D = sparse.csr_matrix(
        (np.concatenate(w), (np.concatenate(i), np.concatenate(j))), shape=(n, len(keys))
    )
    return D, role, matches


def share(keys, loads, systems, *, opened=()):
    """Return the two new (potential, boundary) pairs and a gauge-free ledger.

    Each system is (ungrounded DC stiffness, (rhs, banks), side evidence).
    Rhot is the complete pair resistance. An explicit electrical open retains
    the specified thermal path. Unsupported reversals are never clipped.
    """
    n = len(keys)
    _check(n and len(set(keys)) == n and len(systems) == 2, "passive_contact_set")
    _check(
        {s[2][k]["role"] for s in systems for k in keys} == {"src", "sink"}
        and len({s[2][k]["net"] for s in systems for k in keys}) == 1,
        "passive_net_orientation",
    )
    i0 = np.array([loads[k]["current_A"] for k in keys], float)
    R = np.array([loads[k]["Rhot_ohm"] for k in keys], float)
    _check(
        np.isfinite(R).all() and (R >= 0).all() and np.isfinite(i0).all() and (i0 > 0).all(),
        "passive_parameters",
    )
    active = np.flatnonzero([k not in opened for k in keys])
    _check(len(active), "passive_all_contacts_open")
    _check(
        n <= 64 and n * max(len(s[1][0]) for s in systems) <= 12000000, "passive_response_budget"
    )
    # A feasible reference split on the remaining blades. Every column
    # of C transfers 1 A from the last closed mate to another closed mate.
    base = np.zeros(n)
    base[active] = i0[active] * (i0.sum() / i0[active].sum())
    C = np.eye(n)[:, active[:-1]] - np.eye(n)[:, active[-1:]]
    Z = C.T @ (R[:, None] * C)
    q = R * base
    states = []
    for A, (rhs, banks), evidence in systems:
        D, role, matches = _ports(keys, evidence, banks, len(rhs), i0)
        external = rhs - D @ i0
        rhs0 = external + D @ base
        Q = D @ C
        V = responses(A, np.column_stack((rhs0, Q)))
        Z += Q.T @ V[:, 1:]
        q += D.T @ V[:, 0]
        states.append((V, D, role, matches, external))

    if C.shape[1]:
        _check(
            np.allclose(Z, Z.T, rtol=1e-6, atol=1e-11) and np.linalg.eigvalsh(Z).min() > 0,
            "passive_singular_or_nonreciprocal",
        )
        delta = np.linalg.solve(Z, -(C.T @ q))
    else:
        delta = np.empty(0)
    amps = base + C @ delta
    _check(
        np.isfinite(amps).all()
        and (amps >= 0).all()
        and math.isclose(amps.sum(), i0.sum(), rel_tol=1e-11),
        "passive_reverse_or_imbalance",
    )
    solutions, residuals = [], []
    gradient = R * amps
    external_W = copper_W = 0.0
    for state, (A, (_, banks), _) in zip(states, systems, strict=True):
        V, D, role, matches, external = state
        voltage = V[:, 0] + V[:, 1:] @ delta
        rhs = external + D @ amps
        err = float(np.linalg.norm(A @ voltage - rhs))
        _check(err <= 1e-6 * np.linalg.norm(rhs), "passive_final_kcl")
        residuals.append(err)
        gradient += D.T @ voltage
        external_W += float(external @ voltage)
        copper_W += float(voltage @ (A @ voltage))
        updated = dict(banks)
        updated[role] = [
            (dict(m, amps=float(amps[matches[j]])), i, w) for j, (m, i, w) in enumerate(banks[role])
        ]
        solutions.append((voltage, (rhs, updated)))
    offset = float(gradient[active].mean())
    spread = float(np.ptp(gradient[active]) * 1000)
    _check(spread <= 1e-6, "passive_loop_residual")
    # The board voltage references are independent. Their difference
    # cancels the common loop residual, also in the terminal-work ledger.
    supplied = external_W + offset * float(amps.sum())
    contact_W = float(R @ amps**2)
    balance = supplied - (copper_W + contact_W)
    _check(abs(balance) <= 1e-6 * max(abs(supplied), 1e-4), "passive_electrical_work")
    return solutions, dict(
        currents_A=dict(zip(keys, amps.tolist())),
        prescribed_A=dict(zip(keys, i0.tolist())),
        open_contacts=[k for k in keys if k in opened],
        total_A=float(amps.sum()),
        kcl_residuals_A=residuals,
        closed_loop_spread_mV=spread,
        external_W=supplied,
        contact_W=contact_W,
        copper_W=copper_W,
        residual_W=balance,
    )


def operating_point(sides, loads, currents):
    """Keep the registered prescription immutable and label every reallocated bank."""
    _check(currents.keys() == loads.keys(), "passive_current_set")
    actual = {k: dict(spec, current_A=currents[k]) for k, spec in loads.items()}
    updated = []
    for side in sides:
        banks = {
            k: dict(row, prescribed_A=row["current_A"], current_A=currents[k])
            for k, row in side.evidence.items()
        }
        updated.append(replace(side, evidence=MappingProxyType(banks)))
    return updated, actual
