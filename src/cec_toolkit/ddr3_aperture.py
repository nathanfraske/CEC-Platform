"""Receiver-plane diagnostics for the Micron 4 Gbit Rev N AC150/DC100 example.

Only writes use this screen. The FPGA receiver, other dies and other bins
require their own timing rules. Times are ps and slopes are positive V/ns.
"""

import numpy as np

from .bus_transient import crossing
from .bus_slew import excursion


def reference(t, points, origin, nominal):
    """Piecewise linear receiver-reference disturbance in ps and mV."""
    if points is None:
        return np.full_like(t, nominal, dtype=float)
    data = np.asarray(points, dtype=float)
    if (
        data.ndim != 2
        or data.shape[1] != 2
        or not 2 <= len(data) <= 4096
        or not np.isfinite(data).all()
        or np.any(np.diff(data[:, 0]) <= 0)
        or np.max(abs(data[:, 1])) > 100
    ):
        raise ValueError("invalid_receiver_reference")
    return nominal + np.interp(t - origin, *data.T) / 1000


def _chord(x, y, left, right, setup):
    """Flag a tangent requirement if the normalized rising edge lags setup or leads hold."""
    a, b = left[0], right[0]
    if b <= a:
        raise ValueError("threshold_order")
    use = (x > a) & (x < b)
    slope = (right[1] - left[1]) / (b - a)
    deviation = y[use] - (left[1] + (x[use] - a) * slope)
    if not len(deviation):
        raise ValueError("undersampled_threshold_interval")
    wrong = -deviation if setup else deviation
    return float(slope * 1000), bool(np.max(wrong) > 1e-9)


def _dwell(t, y, arrival, threshold):
    """First continuous interval beyond AC. Do not combine separate excursions."""
    idx = np.flatnonzero((t[1:] > arrival) & (y[:-1] >= threshold) & (y[1:] < threshold))
    if len(idx):
        k = idx[0]
        end = t[k] + (t[k + 1] - t[k]) * (threshold - y[k]) / (y[k + 1] - y[k])
    else:
        end = t[-1]
    return float(end - arrival), bool(len(idx))


def observe(t, signal, centers, ui, kind, *, write, common=None, vdd=1.5):
    """Use the expected order, never pick the most convenient crossing."""
    t = np.asarray(t, dtype=float)
    signal = np.asarray(signal, dtype=float)
    if (
        signal.shape != t.shape
        or not np.isfinite(signal).all()
        or not np.isfinite(t).all()
        or np.any(np.diff(t) <= 0)
        or kind not in ("dq", "dqs", "leg")
        or not centers
    ):
        raise ValueError("invalid_receiver_signal")
    events = []
    for arrival, sign in centers:
        row = dict(expected_ps=float(arrival), sign=sign)
        events.append(row)
        use = (t >= arrival - ui / 2) & (t < arrival + ui / 2)
        x = t[use]
        y = sign * signal[use]
        if len(x) < 8 or t[0] > arrival - ui / 2 or t[-1] < arrival + ui / 2:
            raise ValueError("clipped_receiver_window")
        try:
            tm, slope = crossing(x, y, 1)
            row.update(crossing_ps=tm, local_slope_v_ns=1000 * slope)
            if kind == "dqs":
                cm = float(np.interp(tm, x, common[use]))
                row.update(common_mode_v=cm)
                if write:
                    row["inside_vix"] = abs(cm - vdd / 2) <= 0.15
            if not write or kind == "leg":
                continue
            # Table 29 uses +/-200 mV, not the AC swing or the slope at zero.
            dc = 0.2 if kind == "dqs" else 0.1
            ac = 0.3 if kind == "dqs" else 0.15
            before = crossing(x, y + dc, 1)[0]
            after = crossing(x, y - ac, 1)[0]
            row.update(dc_ps=before, ac_ps=after)
            dwell, ringback = _dwell(t, sign * signal, after, ac)
            row.update(continuous_ac_ps=dwell, observed_ac_exit=ringback)
            if kind == "dqs":
                slew = 400 / (crossing(x, y - 0.2, 1)[0] - before)
                # A conservative ceiling across the 300 mV column of Table 27.
                row.update(differential_v_ns=slew, clears_dwell_ceiling=dwell >= 175.0)
            else:
                setup, ts = _chord(x, y, (tm, 0.0), (after, ac), True)
                hold, th = _chord(x, y, (before, -dc), (tm, 0.0), False)
                row.update(
                    setup_chord_v_ns=setup,
                    hold_chord_v_ns=hold,
                    setup_needs_tangent=ts,
                    hold_needs_tangent=th,
                    clears_dwell_ceiling=dwell >= 105.0,
                )
        except ValueError as exc:
            row["hold"] = str(exc)
    # Count idle-gap crossings in the driven interval. Start/stop transitions
    # outside the declared burst are not data edges.
    window = (t >= centers[0][0] - ui / 2) & (t < centers[-1][0] + ui / 2)
    flips = np.diff(np.sign(signal[window & (signal != 0)]))
    if list(np.sign(flips[flips != 0])) != [s for _, s in centers]:
        for row in events:
            row.setdefault("hold", "unexpected_receiver_transitions")
    return events


def derating(rate, strobe_slew, data_slew, setup):
    """Tables 63/65. Only the unshaded rectangular subset supported here."""
    if rate not in (1066, 1600) or not 2.0 <= strobe_slew <= 4.0 or not 1.0 <= data_slew <= 2.0:
        raise ValueError("slew_outside_supported_derating_cells")
    # All three DQS columns (2,3,4) coincide in this region.
    base = ({1600: 10.0, 1066: 75.0} if setup else {1600: 45.0, 1066: 100.0})[rate]
    delta = np.interp(data_slew, [1.0, 1.5, 2.0], [0.0, 50.0, 75.0] if setup else [0.0, 34.0, 50.0])
    return float(base + delta)


def apertures(strobes, data, rate, read_phase_ps=None):
    """Associate adjacent data boundaries with one declared sampling edge.

    No wraparound, synthetic first or final neighbor or clock optimization.
    """
    if len(strobes) != len(data):
        raise ValueError("beat_count_mismatch")
    rows = []
    for i, (s, a, b) in enumerate(zip(strobes, data, data[1:])):
        row = dict(beat=i)
        rows.append(row)
        if any("hold" in v for v in (s, a, b)):
            row["hold"] = "unresolved_crossing"
            continue
        if read_phase_ps is not None:
            sample = s["crossing_ps"] + read_phase_ps
            row.update(
                before_midpoint_ps=sample - a["crossing_ps"],
                after_midpoint_ps=b["crossing_ps"] - sample,
                hold="fpga_sampling_aperture_unverified",
            )
            continue
        setup = s["crossing_ps"] - a["ac_ps"]
        hold = b["dc_ps"] - s["crossing_ps"]
        row.update(setup_interval_ps=setup, hold_interval_ps=hold)
        problems = []
        if not s["inside_vix"]:
            problems.append("outside_vix")
        if not all(e["clears_dwell_ceiling"] for e in (a, s, b)):
            problems.append("ac_dwell_requires_review")
        if a["setup_needs_tangent"] or b["hold_needs_tangent"]:
            problems.append("tangent_required")
        try:
            ts = derating(rate, s["differential_v_ns"], a["setup_chord_v_ns"], True)
            th = derating(rate, s["differential_v_ns"], b["hold_chord_v_ns"], False)
        except ValueError as exc:
            problems.append(str(exc))
        if problems:
            row["hold"] = ",".join(problems)
        else:
            row.update(
                example_setup_ps=ts,
                example_hold_ps=th,
                example_setup_residual_ps=setup - ts,
                example_hold_residual_ps=hold - th,
            )
    return rows


def rails(t, v, vdd, rate, write):
    """Check individual contiguous excursions, retaining whole-record aggregates."""
    result = excursion(t, v, vdd)
    for key, y in (("above", v - vdd), ("below", -v)):
        pos = np.flatnonzero(y > 0)
        spans = np.split(pos, np.flatnonzero(np.diff(pos) > 1) + 1)
        areas = []
        for span in spans:
            if len(span):
                sl = slice(max(0, int(span[0]) - 1), int(span[-1]) + 2)
                areas.append(excursion(t[sl], v[sl], vdd)[key]["area_v_ps"])
        stats = result[key]
        stats.update(excursions=len(areas), largest_area_v_ps=max(areas, default=0.0))
        if write:
            # Table 26, convert V ns to V ps.
            limit = {1600: 130.0, 1066: 190.0}[rate]
            stats["over_example_limit"] = (
                stats["peak_v"] > 0.4 or stats["largest_area_v_ps"] > limit
            )
    return result
