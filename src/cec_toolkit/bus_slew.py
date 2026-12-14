"""Nonlinear port reduction for the existing passive bus ladder. No timing authority."""

from bisect import bisect_right
from math import isfinite

import numpy as np
from scipy.optimize import brentq
from scipy.sparse import bmat, coo_matrix, diags
from scipy.sparse.linalg import splu

from .bus_transient import Z, build, crossing
from .ibis_source import recover, _cross


class Pad:
    """Exactly merge piecewise-linear knots for fast I(V) and dI/dV."""

    def __init__(self, model):
        lo = max(x[0] for x, y in model.iv.values())
        hi = min(x[-1] for x, y in model.iv.values())
        x = np.unique(np.concatenate([x for x, y in model.iv.values()]))
        x = x[(x >= lo) & (x <= hi)]
        if len(x) < 2:
            raise ValueError("empty_common_iv_range:" + model.name)
        self.x = x.tolist()
        self.name = model.name
        c = model.current(x)
        table = np.array([c, model.current(x, 1, 0) - c, model.current(x, 0, 1) - c]).T
        slopes = np.diff(table, axis=0) / np.diff(x)[:, None]
        self.segments = np.column_stack([slopes, table[:-1] - slopes * x[:-1, None]]).tolist()

    def at(self, v, up=0.0, down=0.0):
        if not self.x[0] <= v <= self.x[-1]:
            raise ValueError("outside_ibis_table:" + self.name)
        i = min(len(self.segments) - 1, bisect_right(self.x, v) - 1)
        a, b, c, d, e, f = self.segments[i]
        slope = a + b * up + c * down
        return slope * v + d + e * up + f * down, slope


def replay(driver, sign, edge):
    """Independent forward integration through both resistors, including C_comp once."""
    pin = Pad(driver)
    results = []
    for fixture, info in zip(driver.fixtures[sign], edge.fixtures):
        r, bias = fixture.ohm, fixture.bias
        v = fixture.v[0]
        history = [v]
        prev = pin.at(v, *edge.k[0])[0] + (v - bias) / r
        for dt, (up, down) in zip(np.diff(edge.t), edge.k[1:]):
            a = 2 * driver.pf / dt
            old = v
            for _ in range(12):
                i, g = pin.at(v, up, down)
                now = i + (v - bias) / r
                residual = a * (v - old) + prev + now
                if abs(residual) < 1e-11:
                    break
                v -= residual / (a + g + 1 / r)
            else:
                raise ValueError("fixture_newton_failure")
            prev = now
            history.append(v)
        # Compare at the original samples in the shared time interval.
        use = fixture.t <= edge.t[-1]
        err = np.interp(fixture.t[use], edge.t, history) - fixture.v[use]
        results.append(
            dict(
                info,
                samples=int(use.sum()),
                total_samples=len(use),
                peak_error_mv=float(np.max(abs(err)) * 1000),
                rms_error_mv=float(np.mean(err**2) ** 0.5 * 1000),
            )
        )
    return results


def characterize(driver, *, unit_box=False, alignment="mean_midpoint"):
    edges = {}
    report = {}
    for sign, name in ((1, "rising"), (-1, "falling")):
        edge = edges[sign] = recover(driver, sign, unit_box=unit_box)
        if alignment == "vtt_half_rail":
            matched = [w for w in driver.fixtures[sign] if abs(w.bias - driver.vdd / 2) < 1e-6]
            if len(matched) != 1:
                raise ValueError("missing_vtt_fixture")
            w = matched[0]
            edge.midpoint_ps = _cross(w.t, w.v, driver.vdd / 2, sign)
        elif alignment != "mean_midpoint":
            raise ValueError("unknown_fixture_alignment")
        report[name] = dict(
            alignment=alignment,
            unit_box=unit_box,
            fixtures=replay(driver, sign, edge),
            max_condition=edge.max_condition,
            coefficient_min=float(edge.k.min()),
            coefficient_max=float(edge.k.max()),
            fraction_outside_unit_interval=float(
                np.mean(np.any((edge.k < 0) | (edge.k > 1), axis=1))
            ),
            fixture_center_ps=edge.midpoint_ps,
        )
    return edges, report


def schedule(t, events, edges):
    """Use one kernel per transition. Discarded tails are measured against DC."""
    times = np.array([e[0] for e in events])
    signs = [e[1] for e in events]
    if (
        not 1 <= len(times) <= 32
        or not np.isfinite(times).all()
        or min(times) <= t[0]
        or max(times) >= t[-1]
        or np.any(np.diff(times) <= 0)
        or any(s not in (-1, 1) for s in signs)
        or any(a == b for a, b in zip(signs, signs[1:]))
    ):
        raise ValueError("invalid_burst")
    steps = np.searchsorted(t, (times[1:] + times[:-1]) / 2)
    weights = np.empty((len(t), 2))
    tails = []
    for a, b, (start, sign) in zip([0, *steps], [*steps, len(t)], events):
        edge = edges[sign]
        ts = t[a:b] - start + edge.midpoint_ps
        initial = [0.0, 1.0] if sign == 1 else [1.0, 0.0]
        if b - a < 4 or not ts[0] < edge.midpoint_ps < ts[-1]:
            raise ValueError("undersampled_burst")
        for j, k in enumerate(edge.k.T):
            weights[a:b, j] = np.interp(ts, edge.t, k, left=initial[j], right=initial[1 - j])
        tails.append(float(np.max(np.abs(weights[[a, b - 1]] - [initial, initial[::-1]]))))
    return weights, max(tails)


def _network(ladder, ports, models, dt):
    def matrix(values, size):
        r, c = zip(*values)
        return coo_matrix((list(values.values()), (r, c)), shape=(size, size)).tocsc()

    n, m = ladder.count, len(ladder.ends)
    watch = np.array(ports).ravel()
    if len(np.unique(watch)) != len(watch):
        raise ValueError("shorted_boundary")
    h = np.zeros(n)
    h[watch] = [model.pf for model in models]
    b = coo_matrix(
        (np.tile([-1.0, 1.0], m), (np.ravel(ladder.ends), np.repeat(np.arange(m), 2))), shape=(n, m)
    ).tocsc()
    mass = bmat(
        [[(matrix(ladder.c, n) + diags(h)) * Z, None], [None, matrix(ladder.l, m) * (1000 / Z)]],
        format="csc",
    )
    op = bmat([[coo_matrix((n, n)), b], [-b.T, coo_matrix((m, m))]], format="csc")
    incidence = np.zeros((n + m, len(watch)))
    incidence[watch, np.arange(len(watch))] = Z
    left = splu(2 / dt * mass - op)
    response = left.solve(incidence)
    return watch, op, left, 2 / dt * mass + op, response


def solve(ladder, ports, models, weights, dt):
    """Port pairs in source, receiver order. Receiver weights must be zero."""
    if (
        not isfinite(dt)
        or dt <= 0
        or weights.ndim != 3
        or weights.shape[1:] != (2 * len(ports), 2)
        or len(models) != 2 * len(ports)
        or not np.isfinite(weights).all()
        or weights[:, 1::2, :].any()
        or not 2 <= len(weights) <= 120000
        or len(weights) * len(ports) > 1000000
        or not 1 <= len(ports) <= 14
    ):
        raise ValueError("invalid_terminal_schedule")
    pins = [Pad(model) for model in models]
    watch, op, left, right, response = _network(ladder, ports, models, dt)
    z = response[watch, :]
    eye = np.eye(len(pins))
    u = np.empty(len(pins))
    amps = np.empty_like(u)
    slopes = np.empty_like(u)

    def evaluate(volt, coeff):
        for j, pin in enumerate(pins):
            amps[j], slopes[j] = pin.at(volt[j], *coeff[j])

    # All inductors short at DC. Solve each conductor's current balance, then
    # recover the inductor currents (including reversed read paths) by MNA.
    for j in range(0, len(pins), 2):
        a, b = pins[j : j + 2]

        def balance(v):
            return a.at(v, *weights[0, j])[0] + b.at(v)[0]

        lo = max(a.x[0], b.x[0], 0.0)
        hi = min(a.x[-1], b.x[-1], max(models[j].vdd, models[j + 1].vdd))
        if lo >= hi or balance(lo) >= 0 or balance(hi) <= 0:
            raise ValueError("no_dc_bracket")
        u[j : j + 2] = brentq(balance, lo, hi)
    evaluate(u, weights[0])
    anchor = np.zeros(op.shape[0])
    rhs = anchor.copy()
    anchor[watch] = 1.0
    rhs[watch] = u - Z * amps
    state = splu(diags(anchor, format="csc") - op).solve(rhs)
    if np.max(abs(state[watch] - u)) > 1e-8:
        raise ValueError("inconsistent_dc")
    result = np.empty(weights.shape[:2])
    result[0] = u
    peak = 0.0
    maximum_iterations = 0
    for idx in range(1, len(weights)):
        rhs = right @ state
        rhs[watch] -= Z * amps
        free = left.solve(rhs)
        for iteration in range(1, 13):
            evaluate(u, weights[idx])
            residual = u + z @ amps - free[watch]
            err = np.max(abs(residual))
            if err < 1e-10:
                break
            u -= np.linalg.solve(eye + z * slopes, residual)
        else:
            raise ValueError("nonlinear_port_newton_failure")
        state = free - response @ amps
        result[idx] = state[watch]
        peak = max(peak, err)
        maximum_iterations = max(maximum_iterations, iteration)
    if not np.isfinite(result).all():
        raise ValueError("nonfinite_port_solution")
    return result, dict(
        max_residual_v=float(peak),
        max_newton_iterations=maximum_iterations,
        steps=len(weights),
        branches=len(ladder.ends),
    )


def excursion(t, v, vdd):
    """Peak, occupancy and volt-time beyond each local rail, using linear segments."""
    report = {}
    for name, y in (("above", v - vdd), ("below", -v)):
        a, b = y[:-1], y[1:]
        fraction = np.ones(len(a))
        fraction[(a <= 0) & (b <= 0)] = 0
        cut = (a > 0) != (b > 0)
        fraction[cut] = np.maximum(a, b)[cut] / np.abs(b - a)[cut]
        durations = np.diff(t) * fraction
        area = durations * (np.maximum(0, a) + np.maximum(0, b)) / 2
        report[name] = dict(
            peak_v=float(max(0, y.max())),
            duration_ps=float(durations.sum()),
            area_v_ps=float(area.sum()),
        )
    return report


def measure(t, signal, centers, ui, thresholds=None, common=None):
    """Sample the expected aperture of every edge, including receiver recrossings."""
    thresholds = thresholds or {}
    events = []
    for arrival, sign in centers:
        use = (t >= arrival - ui / 2) & (t < arrival + ui / 2)
        x, y = t[use], signal[use]
        if len(x) < 5 or t[0] > arrival - ui / 2 or t[-1] < arrival + ui / 2:
            raise ValueError("receiver_window_clipped")
        row = dict(
            sign=sign, expected_ps=float(arrival), min_v=float(y.min()), max_v=float(y.max())
        )
        events.append(row)
        try:
            tm, slope = crossing(x, y, sign)
        except ValueError as err:
            row["hold"] = str(err)
            continue
        row.update(crossing_ps=tm, local_slope_v_ns=1000 * slope)
        if common is not None:
            v = float(np.interp(tm, x, common[use]))
            row["common_mode_v"] = v
            if "vcross_low" in thresholds and "vcross_high" in thresholds:
                row["inside_vcross_range"] = bool(
                    thresholds["vcross_low"] <= v <= thresholds["vcross_high"]
                )
        # The DC threshold is between the two logic levels on the incoming
        # side. Record its crossing independently of the outgoing AC threshold.
        dc = (
            thresholds.get("vdiff_dc")
            if common is not None
            else thresholds.get("vinl_dc" if sign > 0 else "vinh_dc")
        )
        if dc is not None:
            try:
                td, _ = crossing(x, y + sign * abs(dc), sign)
                if td >= tm:
                    raise ValueError("invalid_dc_threshold_order")
                row.update(dc_threshold_ps=td, dc_to_zero_v_ns=1000 * abs(dc) / (tm - td))
            except ValueError as err:
                row["dc_hold"] = str(err)
        # Slew from zero to the active AC threshold. No assumption of a
        # standards-specific tangent, aperture, setup or hold credit.
        level = (
            thresholds.get("vdiff_ac")
            if common is not None
            else thresholds.get("vinh_ac" if sign > 0 else "vinl_ac")
        )
        if level is not None:
            try:
                ta, _ = crossing(x, y - sign * abs(level), sign)
                if ta <= tm:
                    raise ValueError("invalid_threshold_order")
                row.update(ac_threshold_ps=ta, zero_to_ac_v_ns=1000 * abs(level) / (ta - tm))
            except ValueError as err:
                row["ac_hold"] = str(err)
    nonzero = signal[signal != 0]
    # Include idle intervals between sparse DQ changes and the postamble.
    flips = np.diff(np.sign(nonzero))
    if list(np.sign(flips[flips != 0])) != [s for _, s in centers]:
        for event in events:
            event.setdefault("hold", "unexpected_receiver_transitions")
    return events


def trace(routes, case, bindings, events, package_ps, ui_ps, *, refine=1, vref_offset_v=0.0):
    """Drive a native route set with explicitly bound sources, loads and transition times.

    Events are (fixture center in ps, polarity) in the launch frame before package.
    A pure delay is inserted on the FPGA side only. Never add IBIS package RLC.
    """
    names = list(case["ports"])
    direction = case["direction"]
    if (
        direction not in ("read", "write")
        or not 1 <= len(names) <= 14
        or any(set(names) != set(table) for table in (bindings, events, package_ps))
        or any(not isfinite(v) or v < 0 for v in package_ps.values())
        or not isfinite(ui_ps)
        or ui_ps <= 0
        or not isfinite(vref_offset_v)
        or refine not in (1, 2, 4)
    ):
        raise ValueError("invalid_slew_binding")
    read = direction == "read"
    dt = case["dt_ps"] / refine
    duration = case["duration_ps"]
    if (
        not isfinite(dt)
        or dt <= 0
        or not 16 <= duration / dt <= 119998
        or duration / dt * len(names) > 999900
    ):
        raise ValueError("slew_sample_budget")
    t = np.arange(0, duration + dt / 2, dt)
    ladder, ports = build({}, routes, case, refine)
    weights = np.zeros((len(t), 2 * len(names), 2))
    models = []
    tails = {}
    centers = {}
    for j, net in enumerate(names):
        source, load, edges = bindings[net]
        if not source.fixtures or load.fixtures:
            raise ValueError("invalid_slew_direction")
        models.extend((source, load))
        delay = package_ps[net]
        launch = [(a + (0 if read else delay), s) for a, s in events[net]]
        if any(b - a < ui_ps - 1e-5 for (a, _), (b, _) in zip(launch, launch[1:])):
            raise ValueError("overlapping_transition_windows")
        weights[:, 2 * j], tails[net] = schedule(t, launch, edges)
        flight = sum(r["ps"] for r in routes[net])
        centers[net] = [(a + delay + flight, s) for a, s in events[net]]
    volts, diagnostics = solve(ladder, ports, models, weights, dt)
    report = dict(
        direction=direction,
        dt_ps=dt,
        cell_ps=case["cell_ps"] / refine,
        field_step_mm=case["field_step_mm"] / refine,
        solver=diagnostics,
        tail_delta=tails,
        release_authority=False,
        ports={},
        pairs={},
        holds=[
            "sensitivity_only",
            "package_is_delay_only",
            "fixture_time_origin_removed",
            "no_receiver_derating",
            "no_turnaround_or_power_noise",
        ],
    )
    if max(tails.values()) > 0.05:
        report["holds"].append("drive_kernel_truncation")
    rx = {}
    paired = {net for pair in case["pairs"] for net in pair}
    for j, net in enumerate(names):
        source, load, _ = bindings[net]
        src = volts[:, 2 * j]
        raw = volts[:, 2 * j + 1]
        rx[net] = np.interp(t - package_ps[net], t, raw) if read else raw
        if read and centers[net][0][0] - ui_ps / 2 < package_ps[net]:
            raise ValueError("read_delay_prehistory_clipped")
        ref = load.vdd / 2 + (0 if net in paired else vref_offset_v)
        if not 0 < ref < load.vdd:
            raise ValueError("invalid_receiver_threshold")
        report["ports"][net] = dict(
            driver=source.name,
            driver_column=source.column,
            driver_c=source.temperature,
            source_vdd_v=source.vdd,
            source_c_comp_pf=source.pf,
            source_low_v=float(src.min()),
            source_high_v=float(src.max()),
            receiver_vdd_v=load.vdd,
            receiver_c_comp_pf=load.pf,
            model_thresholds=load.thresholds,
            load=load.name,
            load_column=load.column,
            load_c=load.temperature,
            odt=load.submodel,
            package_ps=package_ps[net],
            threshold_v=ref,
            rx_low_v=float(raw.min()),
            rx_high_v=float(raw.max()),
            source_rails=excursion(t, src, source.vdd),
            receiver_rails=excursion(t, raw, load.vdd),
            edges=measure(
                t, rx[net] - ref, centers[net], ui_ps, {} if net in paired else load.thresholds
            ),
        )
    for pos, neg in case["pairs"]:
        if (
            pos == neg
            or len(centers[pos]) != len(centers[neg])
            or any(
                s != -r or abs(a - b) >= ui_ps / 2
                for (a, s), (b, r) in zip(centers[pos], centers[neg])
            )
        ):
            raise ValueError("incompatible_strobe_events")
        common = (rx[pos] + rx[neg]) / 2
        middle = [((a + b) / 2, s) for (a, s), (b, _) in zip(centers[pos], centers[neg])]
        rows = measure(t, rx[pos] - rx[neg], middle, ui_ps, bindings[pos][1].thresholds, common)
        report["pairs"][pos + "/" + neg] = rows
        for row, p, n in zip(rows, report["ports"][pos]["edges"], report["ports"][neg]["edges"]):
            if all("crossing_ps" in x for x in (row, p, n)):
                row["half_rail_p_minus_n_ps"] = p["crossing_ps"] - n["crossing_ps"]
            if row.get("inside_vcross_range") is False:
                report["holds"].append("outside_model_vcross")
    groups = [v["edges"] for v in report["ports"].values()] + list(report["pairs"].values())
    if any(
        "hold" in edge or "ac_hold" in edge or "dc_hold" in edge
        for group in groups
        for edge in group
    ):
        report["holds"].append("ambiguous_or_missing_receiver_crossing")
    return report, t, rx


def mesh_difference(coarse, fine):
    """Compare identical excitations. Report missing edges, never compare a surviving subset."""
    if (
        any(
            coarse[key] != fine[key]
            for key in ("direction", "events", "ui_ps", "fit_key", "package_indices", "dci_ohm")
        )
        or any(coarse[k] != 2 * fine[k] for k in ("dt_ps", "cell_ps", "field_step_mm"))
        or coarse["ports"].keys() != fine["ports"].keys()
        or coarse["pairs"].keys() != fine["pairs"].keys()
    ):
        raise ValueError("incomparable_slew_meshes")
    peaks = {}

    def compare(a, b):
        if len(a) != len(b) or not a:
            raise ValueError("incomplete_slew_mesh")
        for x, y in zip(a, b):
            if (
                any(k in x or k in y for k in ("hold", "ac_hold", "dc_hold"))
                or x["sign"] != y["sign"]
                or x["expected_ps"] != y["expected_ps"]
            ):
                raise ValueError("ambiguous_mesh_crossings")
            for k in (
                "crossing_ps",
                "local_slope_v_ns",
                "half_rail_p_minus_n_ps",
                "common_mode_v",
                "zero_to_ac_v_ns",
                "dc_to_zero_v_ns",
            ):
                if k in x or k in y:
                    peaks[k] = max(peaks.get(k, 0.0), abs(x[k] - y[k]))

    for net, a in coarse["ports"].items():
        b = fine["ports"][net]
        if any(
            a[k] != b[k]
            for k in ("load", "driver", "load_column", "driver_column", "threshold_v", "package_ps")
        ):
            raise ValueError("incomparable_slew_ports")
        compare(a["edges"], b["edges"])
    for pair, a in coarse["pairs"].items():
        compare(a, fine["pairs"][pair])
    return peaks
