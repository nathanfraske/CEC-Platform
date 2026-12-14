"""Loaded multi-terminal ladders with branched ranks, partial coupling and series loss.

Units are ps, pF, nH, ohm and A. Positive terminal current enters the pin.
"""

from dataclasses import dataclass, replace

import numpy as np
from scipy.sparse import bmat, coo_matrix, diags
from scipy.sparse.linalg import splu

from .bus_slew import Pad
from .bus_transient import Z, Ladder, crossing
from .ibis_source import Terminal, number


def finite(value, minimum=0.0, maximum=1e4):
    if type(value) not in (int, float) or not np.isfinite(value) or not minimum <= value <= maximum:
        raise ValueError("invalid_channel_parameter")
    return value


@dataclass
class Boundary:
    node: int
    model: Terminal
    weights: np.ndarray


def package_pins(memory):
    """Extract one set of x8 per-pin values. Full package matrices are excluded."""
    name = "MT41J512M8RH"
    indices = memory.index.get(("component", name), [])
    if len(indices) != 1:
        raise ValueError("missing_x8_component")
    expected = {"DQS", "DQS#", *(f"DQ{n}" for n in range(8))}
    out = {}
    for k, _, rows in memory.sections[indices[0] + 1 :]:
        if k == "component":
            break
        if k != "pin":
            continue
        for line in rows:
            pad, sig, role, *rlc = line.split()
            if sig in expected:
                if (
                    sig in out
                    or role != ("DQS" if sig.startswith("DQS") else "DQ")
                    or len(rlc) != 3
                ):
                    raise ValueError("invalid_x8_package_pin")
                r, inductance, c = map(number, rlc)
                out[sig] = dict(
                    pin=pad,
                    r_ohm=finite(r),
                    l_nh=finite(inductance * 1e9, 1e-6),
                    c_pf=finite(c * 1e12),
                )
    if set(out) != expected or len({p["pin"] for p in out.values()}) != 10:
        raise ValueError("incomplete_x8_package")
    return out


def series_section(ladder, resistance, a, section, *, ball=False):
    """Series R,L and shunt C. DRAM C is at the ball. Socket C is split."""
    r, inductance, c = (section[k] for k in ("r_ohm", "l_nh", "c_pf"))
    b = ladder.node()
    edge = ladder.edge(a, b)
    resistance[edge] = finite(r, 0, 100)
    ladder.l[edge, edge] = finite(inductance, 1e-6, 100)
    ladder.c[a, a] += finite(c, 0, 100) * (1 if ball else 0.5)
    if not ball:
        ladder.c[b, b] += c / 2
    return b


def line(ladder, resistance, node, spec, step):
    ps = finite(spec["ps"], 0.001, 2000)
    before = len(ladder.ends)
    end = ladder.line(node, ps, finite(spec["ohm"], 1.0, 250.0), step)
    count = len(ladder.ends) - before
    for k in range(before, before + count):
        resistance[k] = finite(spec["r_ohm"], 0, 100) / count
    return end


def switched_load(load, gate):
    """Stamp base clamps once and multiply only the additional ODT current."""
    extra = {k: v for k, v in load.iv.items() if k.startswith("odt_")}
    if set(extra) != {"odt_gnd_clamp", "odt_power_clamp"} or not load.submodel:
        raise ValueError("unbound_switched_odt")
    if not np.all(np.isfinite(gate)) or np.any((gate < 0) | (gate > 1)):
        raise ValueError("invalid_odt_gate")
    lo = max(x[0] for x, _ in extra.values())
    hi = min(x[-1] for x, _ in extra.values())
    x = np.unique(np.concatenate([x for x, _ in extra.values()]))
    x = x[(x >= lo) & (x <= hi)]
    if len(x) < 2:
        raise ValueError("no_common_odt_range")
    y = sum(np.interp(x, s, i) for s, i in extra.values())
    iv = {k: v for k, v in load.iv.items() if k not in extra}
    # Pad uses its first coefficient as a generic multiplier on this table.
    iv["pullup"] = (x, y)
    return replace(load, iv=iv), np.column_stack([gate, np.zeros_like(gate)])


def _matrix(values, size):
    r, c = zip(*values)
    return coo_matrix((list(values.values()), (r, c)), shape=(size, size)).tocsc()


def simulate(ladder, resistance, boundaries, probes, dt, *, floating_initial_v=None):
    """Trapezoidal integration with a sparse linear interior and nonlinear port reduction.

    The full DC circuit is solved before the first step. A passive branch can
    have a different DC voltage from the driver due to series IR drop.
    """
    finite(dt, 0.01, 10.0)
    n, m = ladder.count, len(ladder.ends)
    count = len(boundaries)
    if not 1 <= count <= 44 or not 1 <= len(probes) <= 100 or not m:
        raise ValueError("terminal_budget")
    nodes = np.array([p.node for p in boundaries])
    if len(set(nodes)) != count or any(v not in range(n) for v in [*nodes, *probes]):
        raise ValueError("invalid_channel_nodes")
    steps = len(boundaries[0].weights)
    if not 2 <= steps <= 120000 or steps * (count + len(probes)) > 4000000:
        raise ValueError("channel_sample_budget")
    weights = np.array([b.weights for b in boundaries])
    if weights.shape != (count, steps, 2) or not np.isfinite(weights).all():
        raise ValueError("invalid_terminal_weights")
    pads = [Pad(b.model) for b in boundaries]
    c = np.zeros(n)
    c[nodes] = [finite(b.model.pf) for b in boundaries]
    r = np.zeros(m)
    for k, resistor in resistance.items():
        if k not in range(m):
            raise ValueError("unknown_loss_branch")
        r[k] = finite(resistor)
    b = coo_matrix(
        (np.tile([-1.0, 1.0], m), (np.ravel(ladder.ends), np.repeat(np.arange(m), 2))), shape=(n, m)
    ).tocsc()
    mass = bmat(
        [[(_matrix(ladder.c, n) + diags(c)) * Z, None], [None, _matrix(ladder.l, m) * (1000 / Z)]],
        format="csc",
    )
    # Branch state is Z times amperes, so a drop R*I multiplies state by R/Z.
    op = bmat([[coo_matrix((n, n)), b], [-b.T, -diags(r / Z)]], format="csc")
    amps = np.empty(count)
    slopes = np.empty(count)

    def evaluate(v, i):
        for j, pin in enumerate(pads):
            amps[j], slopes[j] = pin.at(v[j], *weights[j, i])

    v = np.array([p.model.vdd / 2 for p in boundaries])
    diag = np.zeros(n + m)
    rhs = diag.copy()
    precharged = False
    for _ in range(32):
        evaluate(v, 0)
        diag[nodes] = Z * slopes
        rhs[nodes] = Z * (slopes * v - amps)
        try:
            state = splu(diags(diag, format="csc") - op).solve(rhs)
        except RuntimeError as exc:
            if floating_initial_v is None or np.any(weights[:, 0, :]) or np.any(slopes):
                raise ValueError("floating_or_singular_dc") from exc
            # An explicitly declared uniform charge is a permissible initial
            # state only with every port undriven, balanced and high impedance.
            state = np.zeros(n + m)
            state[:n] = finite(floating_initial_v, 0, min(p.model.vdd for p in boundaries))
            precharged = True
            break
        if max(abs(state[nodes] - v)) < 1e-10:
            break
        v = state[nodes]
    else:
        raise ValueError("loaded_dc_not_converged")
    v = state[nodes]
    evaluate(v, 0)
    error = op @ state
    error[nodes] -= Z * amps
    if not np.isfinite(error).all() or max(abs(error)) > 1e-8:
        raise ValueError("inconsistent_loaded_dc")
    load = np.zeros((n + m, count))
    load[nodes, np.arange(count)] = Z
    lu = splu(2 / dt * mass - op)
    right = 2 / dt * mass + op
    impulse = lu.solve(load)
    z = impulse[nodes]
    eye = np.eye(count)
    results = np.empty((len(probes), steps))
    results[:, 0] = state[probes]
    peak = 0.0
    worst = 0
    for i in range(1, steps):
        rhs = right @ state
        rhs[nodes] -= Z * amps
        free = lu.solve(rhs)
        for iteration in range(1, 13):
            evaluate(v, i)
            residual = v + z @ amps - free[nodes]
            err = max(abs(residual))
            if err < 1e-10:
                break
            v -= np.linalg.solve(eye + z * slopes, residual)
        else:
            raise ValueError("loaded_newton_failure")
        peak = max(peak, err)
        worst = max(worst, iteration)
        state = free - impulse @ amps
        results[:, i] = state[probes]
    if not np.isfinite(results).all():
        raise ValueError("nonfinite_loaded_response")
    return results, dict(
        steps=steps,
        branches=m,
        terminals=count,
        floating_initial_v=floating_initial_v if precharged else None,
        max_residual_v=float(peak),
        dc_residual_v=float(max(abs(error))),
        max_newton_iterations=worst,
    )


def fixture_center(driver, edge, sign, package, ohm, dt=0.5):
    """Recover the first unique half-supply crossing at a loaded timing plane."""
    t = np.arange(0, edge.t[-1], dt)
    k = np.column_stack([np.interp(t, edge.t, w) for w in edge.k.T])
    ref = driver.vdd / 2
    if package is None:
        # Exact resistive fixture can be integrated at the same node by
        # folding its linear I/V into the driver's always-present current.
        x = np.unique(np.concatenate([x for x, y in driver.iv.values()]))
        iv = driver.iv | {"fixture": (x, (x - ref) / ohm)}
        driver = replace(driver, iv=iv)
        pad = Pad(driver)
        from scipy.optimize import brentq

        v = brentq(lambda x: pad.at(x, *k[0])[0], 0, driver.vdd)
        prev = pad.at(v, *k[0])[0]
        wave = [v]
        a = 2 * driver.pf / dt
        for up, down in k[1:]:
            old = v
            for _ in range(12):
                now, g = pad.at(v, up, down)
                residual = a * (v - old) + now + prev
                if abs(residual) < 1e-11:
                    break
                v -= residual / (a + g)
            else:
                raise ValueError("timing_fixture_failure")
            wave.append(v)
            prev = now
        wave = np.asarray(wave)
    else:
        ladder = Ladder()
        loss = {}
        ball = ladder.node()
        die = series_section(ladder, loss, ball, package, ball=True)
        x = np.array([-driver.vdd, 2 * driver.vdd])
        load = Terminal(
            "fixture",
            driver.column,
            "input",
            driver.vdd,
            driver.temperature,
            0.0,
            {},
            {"gnd_clamp": (x, (x - ref) / ohm)},
            {},
            None,
        )
        signals, _ = simulate(
            ladder,
            loss,
            [Boundary(die, driver, k), Boundary(ball, load, np.zeros_like(k))],
            [ball],
            dt,
        )
        wave = signals[0]
    return crossing(t, wave - ref, sign)[0]
