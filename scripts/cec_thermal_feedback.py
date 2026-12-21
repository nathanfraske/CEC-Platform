"""Steady two-board fixed point with passive parallel contacts.

The ordinary prescribed runs are independent controls. This calculation
retains their registration and external loads, never their final watts.
"""

from collections import defaultdict
import math

import numpy as np
from scipy import sparse
from scipy.sparse.linalg import LinearOperator

import cec_thermal_fem as fem
import cec_thermal_joints as joint
import cec_thermal_passive as passive
from cec_thermal_joints import _check


def electrical(plates, loads, temperatures, opened=()):
    """One global update. Each net reuses a factor only within this temperature state."""
    groups = defaultdict(list)
    for key, mate in plates[0]["side"].register:
        groups[mate.net].append(key)
    currents, checks = {}, {}
    watts, fields = [], [{}, {}]
    for p in plates:
        q = np.zeros(p["side"].total)
        q[p["mask"]] = p["fixed"]
        watts.append(q)
    for net in sorted(set(plates[0]["currents"]) | set(plates[1]["currents"])):
        if net in groups:
            keys = groups[net]
            systems = [p["system"](net, t) for p, t in zip(plates, temperatures, strict=True)]
            pairs, evidence = passive.share(
                keys,
                loads,
                [
                    (A, bc, p["side"].evidence)
                    for p, (A, bc, _) in zip(plates, systems, strict=True)
                ],
                opened=opened,
            )
            currents.update(evidence["currents_A"])
            checks[net] = evidence
            for i, (v, boundary) in enumerate(pairs):
                fields[i][net] = systems[i][2](v, boundary, watts[i])
            del systems, pairs
        else:
            for i, p in enumerate(plates):
                if net not in p["currents"]:
                    continue
                A, bc, finish = p["system"](net, temperatures[i])
                v = passive.responses(A, bc[0][:, None])[:, 0]
                fields[i][net] = finish(v, bc, watts[i])
                del A, finish
    for p, q, f in zip(plates, watts, fields, strict=True):
        _check(
            f.keys() == p["currents"].keys()
            and not q[~p["mask"]].any()
            and np.isfinite(q).all()
            and np.all(q >= -1e-13)
            and math.isclose(
                float(q.sum()),
                sum(r["total_W"] for r in f.values()) + float(p["fixed"].sum()),
                rel_tol=1e-9,
                abs_tol=1e-10,
            ),
            "feedback_power_ledger",
        )
    return currents, checks, watts, fields


def _operator(plates, loads, distributed):
    """Eliminate each isothermal joint, retaining a low-rank correction."""
    sides = [p["side"] for p in plates]
    B, g, _ = joint.linear_terms(*sides, loads)
    mask = np.concatenate([p["mask"] for p in plates])
    U = B[:, mask]
    if distributed:
        # Y[k,j] is the conductance from joint k into metal node j.
        ga = np.array([loads[k]["ga_W_K"] for k, _ in sides[0].register])
        gb = np.array([loads[k]["gb_W_K"] for k, _ in sides[0].register])
        Y = sparse.diags(ga) @ U.maximum(0) - sparse.diags(gb) @ U.minimum(0)
        diag = np.asarray(Y.sum(axis=0)).ravel()

        def transfer(t):
            return diag * t - Y.T @ ((Y @ t) / (ga + gb))
    else:

        def transfer(t):
            return U.T @ (g * (U @ t))

    return transfer, mask


def _factor(A):
    """Factor a positive thermal block once per geometry."""
    import cvxopt as cv
    from cvxopt import cholmod

    tri = sparse.tril(A, format="coo")
    matrix = cv.spmatrix(tri.data, tri.row.astype(np.int64), tri.col.astype(np.int64), A.shape)
    factor = cholmod.symbolic(matrix)
    cholmod.numeric(matrix, factor)

    def solve(b):
        v = cv.matrix(b)
        cholmod.solve(factor, v)
        return np.asarray(v).copy().reshape(b.shape)

    return solve


def _distributed_solver(plates, loads, log):
    """Condense the finite boards to the small set of joint temperatures."""
    sides = [p["side"] for p in plates]
    keys = [key for key, _ in sides[0].register]
    count = len(keys)
    _check(sum(len(p["rise"]) for p in plates) <= 2400000, "volume_pair_node_budget")
    _check(count * sum(len(p["rise"]) for p in plates) <= 50000000, "volume_contact_budget")
    reference = min(p["ambient"] for p in plates)
    reduced = np.zeros((count, count))
    blocks = []
    for side, p in zip(sides, plates, strict=True):
        i, j, w = [], [], []
        for k, key in enumerate(keys):
            nodes, weights = side.weights[key]
            i.append(np.full(len(nodes), k))
            j.append(nodes)
            w.append(weights * loads[key]["g" + side.name + "_W_K"])
        Y = sparse.csr_matrix(
            (np.concatenate(w), (np.concatenate(i), np.concatenate(j))), shape=(count, side.total)
        )[:, p["mask"]]
        diag = np.asarray(Y.sum(axis=0)).ravel()
        solve = _factor(p["A"] + sparse.diags(diag))
        response = solve(Y.T.toarray())
        reduced += np.diag(np.asarray(Y.sum(axis=1)).ravel()) - Y @ response
        blocks.append((solve, Y, response, diag, p["ambient"] - reference))
        log("condensed board", side.name)
    _check(
        np.allclose(reduced, reduced.T, atol=1e-10) and np.linalg.eigvalsh(reduced).min() > 0,
        "feedback_joint_response",
    )

    def update(watts, actual):
        rhs = np.array([actual[k]["current_A"] ** 2 * actual[k]["Rhot_ohm"] for k in keys])
        fields = []
        for q, p, (solve, Y, response, diag, offset) in zip(watts, plates, blocks, strict=True):
            u = solve(q[p["mask"]] - diag * offset)
            rhs += Y @ (u + offset)
            fields.append(u)
        joint_rise = np.linalg.solve(reduced, rhs)
        return np.concatenate(
            [u + block[2] @ joint_rise for u, block in zip(fields, blocks, strict=True)]
        )

    return update


def iterate(plates, loads, log, *, distributed, opened=(), curves=None):
    """Iterate resistivity, current split, land exchange and both full heat equations."""
    import pyamg

    curves = {} if curves is None else curves
    passive.validate_curves(curves, loads)
    _check(len(set(opened)) == len(opened) and set(opened) <= loads.keys(), "passive_open_set")
    sides = [p["side"] for p in plates]
    transfer, mask = _operator(plates, loads, distributed)
    ambient = np.concatenate([np.full(len(p["rise"]), p["ambient"]) for p in plates])
    cuts = [len(plates[0]["rise"])]
    previous = np.concatenate([p["rise"] for p in plates])
    history, prior = [], None
    blocks = [p["A"] for p in plates]
    log("feedback thermal unknowns", len(previous), "distributed", distributed)
    if distributed:
        update = _distributed_solver(plates, loads, log)
    else:
        pre = [pyamg.ruge_stuben_solver(A, max_coarse=200).aspreconditioner() for A in blocks]

    def apply(vec, operations):
        return np.concatenate(
            [op @ x for op, x in zip(operations, np.split(vec, cuts), strict=True)]
        )

    shape = (len(previous),) * 2
    if not distributed:
        M = LinearOperator(shape, matvec=lambda v: apply(v, pre), dtype=float)
    A = LinearOperator(shape, matvec=lambda v: apply(v, blocks) + transfer(v), dtype=float)

    def full(v):
        t = np.zeros(len(mask))
        t[mask] = ambient + v
        return np.split(t, [sides[0].total])

    for i in range(20):
        currents, checks, watts, fields = electrical(plates, loads, full(previous), opened)
        banks, actual = passive.operating_point(sides, loads, currents)
        # Total conductance stays fixed. Only the Joule source changes.
        _, _, P = joint.linear_terms(*banks, actual)
        rhs = np.concatenate(watts)[mask] + P[mask] - transfer(ambient)
        if distributed:
            rise = update(watts, actual)
        else:
            rise, _ = fem.solve_spd(A, rhs, start=previous, backend="amg", pre=M)
        _check(
            np.linalg.norm(A @ rise - rhs) <= 1e-6 * max(1e-6, np.linalg.norm(rhs))
            and (ambient + rise).min() >= ambient.min() - 1e-7,
            "feedback_thermal_residual",
        )
        delta = float(np.max(abs(rise - previous)))
        loss = np.array(
            [r["total_W"] for f in fields for r in f.values()]
            + [currents[k] ** 2 * loads[k]["Rhot_ohm"] for k in loads]
        )
        amps = np.array([currents[k] for k in loads])
        resistance_change = 0.0
        if curves:
            _, _, trial = joint.evaluate(*banks, actual, *full(rise), distributed=distributed)
            loads, resistance_change = passive.at_temperature(loads, curves, trial)
        change = movement = None
        if prior is not None:
            change = float((abs(loss - prior[0]) / np.maximum(1e-12, prior[0])).max())
            movement = float(abs(amps - prior[1]).max())
        history.append(
            dict(
                iteration=i,
                update_K=delta,
                max_relative_loss_change=change,
                max_current_change_A=movement,
                max_relative_contact_resistance_change=resistance_change,
                peaks_K=[float(x.max()) for x in np.split(rise, cuts)],
                board_W=[float(q.sum()) for q in watts],
                currents_A=currents,
            )
        )
        log("feedback", i, delta, change, movement)
        if (
            prior is not None
            and delta <= 1e-4
            and change <= 1e-6
            and movement <= 1e-6
            and resistance_change <= 1e-8
        ):
            break
        previous, prior = rise, (loss, amps)
    else:
        raise ValueError("feedback_electrothermal_not_converged")
    temps = full(rise)
    # Close the last staggered step. Use the resulting currents and
    # watts in every final thermal residual and in the saved ledgers.
    final, checks, corrected, fields = electrical(plates, loads, temps, opened)
    last_A = max(abs(final[k] - currents[k]) for k in loads)
    last_W = max(float(np.abs(a - b).sum()) for a, b in zip(watts, corrected, strict=True))
    _check(
        last_A <= 1e-6 and last_W <= 1e-6 * max(1e-6, sum(q.sum() for q in watts)),
        "feedback_final_state_mismatch",
    )
    banks, actual = passive.operating_point(sides, loads, final)
    watts = corrected
    qa, qb, ledger = joint.evaluate(*banks, actual, *temps, distributed=distributed)
    _, last_R = passive.at_temperature(loads, curves, ledger)
    _check(last_R <= 1e-8, "feedback_final_resistance_mismatch")
    ledger.update(
        scope="passive electrical sharing with declared resistance tables"
        if curves
        else "passive electrical sharing, fixed hot resistance",
        final_relative_resistance_correction=last_R,
        branch_currents_verified=False,
        branch_basis="solved_passive",
        foot_model="distributed" if distributed else "mean",
    )
    _check(
        math.isclose(
            ledger["loss_W"],
            sum(c["contact_W"] for c in checks.values()),
            rel_tol=1e-10,
            abs_tol=1e-12,
        ),
        "feedback_pair_loss",
    )
    rejected = 0.0
    boards = {}
    for p, t, q, w, f in zip(plates, temps, (qa, qb), watts, fields, strict=True):
        on = p["mask"]
        u = t[on] - p["ambient"]
        applied = (w + q)[on]
        err = float(np.linalg.norm(p["A"] @ u - applied))
        cooling = float(p["cooling"] @ u)
        _check(
            err <= 1e-6 * max(1e-6, np.linalg.norm(applied))
            and abs(cooling - applied.sum()) <= 1e-6 * max(1.0, abs(cooling)),
            "feedback_board_energy",
        )
        rejected += cooling
        peak = int(np.flatnonzero(on)[np.argmax(u)])
        name = p["side"].name
        p.update(solution=u, fields=f, watts=w[on], exchange=q)
        row = boards[name] = dict(
            rise_K=float(u.max()),
            peak_C=float(t[peak]),
            limit_K=p["limit"],
            exceeded=bool(u.max() > p["limit"]),
            board_W=float(w.sum()),
            rejected_W=cooling,
            joint_W=float(q.sum()),
            l2_residual_W=err,
            copper_W={net: x["total_W"] for net, x in f.items()},
            equivalent_drop_mV={
                net: 1000 * x["total_W"] / p["currents"][net] for net, x in f.items()
            },
            terminal_span_mV={net: x["contact_support_span_mV"] for net, x in f.items()},
            bank_potentials={net: x["bank_potentials"] for net, x in f.items()},
            fields=f,
        )
        if "report" in p:
            p["report"](row, peak, u, w)
        else:
            g = p["grid"]
            row.update(peak_mm=g.point(peak), peak_layer=g.layers[peak // g.n])
    balance = float(sum(w.sum() for w in watts) + ledger["loss_W"] - rejected)
    _check(abs(balance) <= 1e-6 * max(1.0, abs(rejected)), "feedback_combined_heat")
    return dict(
        boards=boards,
        ledger=ledger,
        iterations=history,
        final_current_correction_A=last_A,
        final_power_correction_l1_W=last_W,
        nets=checks,
        combined_residual_W=balance,
        peak_joint_C=max(c["Tjoint_C"] for c in ledger["contacts"].values()),
    )
