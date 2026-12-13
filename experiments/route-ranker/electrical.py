"""Score a characterized route with explicit electrical models and limits."""

import math

import numpy as np

from cec_hf_channel import Section
from cec_multiconductor import discontinuity_chain, extract, line_chain, mixed_mode, scattering


def db(value):
    return 20. * np.log10(np.maximum(np.abs(value), 1e-15))


def impedance(capacitance, inductance):
    values, vectors = np.linalg.eigh(inductance)
    root = (vectors * np.sqrt(values)) @ vectors.T
    delays, modes = np.linalg.eigh(root @ capacitance @ root)
    return root @ (modes / np.sqrt(delays)) @ modes.T @ root


def skew_interval(route):
    package = route.get("package_skew_ps", [0., 0.])
    pcb = route.get("pcb_skew_ps", 0.)
    if len(package) != 2 or not np.isfinite([*package, pcb]).all() or package[0] > package[1]:
        raise ValueError("Package skew requires an ordered, finite interval")
    return pcb + package[0], pcb + package[1]


def signal_geometry(route):
    fields = {"unpaired_mm", "return_gap_mm", "stitch_gap_mm"}
    missing = (fields & route["limits"].keys()) - route.keys()
    if missing:
        raise ValueError(f"Missing declared route geometry: {', '.join(sorted(missing))}")
    metrics = {field: float(route[field]) for field in sorted(fields & route.keys())}
    if any(not math.isfinite(value) or value < 0 for value in metrics.values()):
        raise ValueError("Route gap dimensions must be finite and nonnegative")
    if route["kind"] == "pair":
        if "skew_ps" in route["limits"] and not {"package_skew_ps", "pcb_skew_ps"} <= route.keys():
            raise ValueError("A skew limit requires PCB skew and a package interval")
        metrics["skew_ps"] = max(map(abs, skew_interval(route)))
    return metrics


def _delay_extremum(a, b, frequencies, interval, *, minimum=False):
    """Exact |a exp(-jwt) + b| envelope at each frequency for a matched delay."""
    lo, hi = interval
    w = 2 * np.pi * np.asarray(frequencies) * 1e-12
    phase = np.angle(a * b.conj()) + (np.pi if minimum else 0.)
    # First constructive (or destructive) stationary point in the interval.
    t = lo + np.mod(phase - w * lo, 2*np.pi) / np.where(w == 0, 1., w)
    delays = np.stack([np.full_like(w, lo), np.full_like(w, hi), np.minimum(t, hi)])
    values = np.abs(a * np.exp(-1j * w * delays) + b)
    idx = (np.argmin if minimum else np.argmax)(values, axis=0), np.arange(len(w))
    return db(values[idx]), delays[idx].tolist()


def signal(route, frequencies):
    kind = route["kind"]
    paired = kind == "pair"
    count = 4 if paired else 2
    transform = mixed_mode(((0, 1), (2, 3)) if paired else (), count)
    ref = route["target_ohm"] / (2 if paired else 1)
    cascade = np.broadcast_to(np.eye(2*count), (len(frequencies), 2*count, 2*count)).copy()
    stimulus = np.zeros(count)
    stimulus[0] = 1
    if paired:
        stimulus[1] = -1
    section_values = []
    transitions = 0
    for entry in route["sections"]:
        if "via" in entry:
            repeats = entry.get("count", 1)
            if type(repeats) is not int or repeats < 1:
                raise ValueError("A via section must have a positive integer count")
            stage = discontinuity_chain(frequencies, count, ref, **entry["via"])
            for _ in range(repeats):
                cascade = cascade @ stage
            transitions += repeats
            continue
        section = Section.from_json(entry["stack"])
        conductors = tuple(map(tuple, entry["strips_mm"]))
        if len(conductors) != count:
            raise ValueError("Expected independent victim and aggressor ports")
        grounds = tuple(map(tuple, entry.get("guards_mm", ())))
        capacitance, inductance = extract(section, conductors, grounds,
                                         step_mm=route.get("mesh_mm", .018))
        cascade = cascade @ line_chain(frequencies, entry["length_mm"], capacitance, inductance, ref)
        section_values.append(float(stimulus @ impedance(capacitance, inductance) @ stimulus))
    if not section_values:
        raise ValueError("Expected a finite-length uniform section")
    transmitted = scattering(cascade) @ transform.T
    waves = transform @ transmitted
    aggressor = 2 if paired else 1
    near = db(waves[:, 0, aggressor])
    far = db(waves[:, count, aggressor])
    s11 = db(waves[:, 0, 0])
    s21 = db(waves[:, count, 0])
    if paired:
        # A matched line at the receive end introduces relative phase only.
        # Maximize each output independently over the continuous skew interval.
        bounds = skew_interval(route)
        p, n = transmitted[:, count:count+2].transpose(1, 0, 2) / np.sqrt(2.)
        s21, at_s21 = _delay_extremum(p[:, 0], -n[:, 0], frequencies, bounds, minimum=True)
        common, at_common = _delay_extremum(p[:, 0], n[:, 0], frequencies, bounds)
        far, at_far = _delay_extremum(p[:, aggressor], -n[:, aggressor], frequencies, bounds)
    metrics = dict(
        impedance_error_pct=100 * max(abs(v/ref/(2 if paired else 1) - 1) for v in section_values),
        return_loss_db=-float(np.max(s11)), mismatch_loss_db=-float(np.min(s21)),
        near_crosstalk_db=float(np.max(near)), far_crosstalk_db=float(np.max(far)),
        crosstalk_db=float(max(np.max(near), np.max(far))),
        signal_transitions=transitions,
        extra_signal_transitions=max(0, transitions - route.get("required_signal_transitions", 0)),
    )
    metrics.update(signal_geometry(route))
    if paired:
        metrics["mode_conversion_db"] = float(np.max(common))
    traces = dict(frequency_hz=list(frequencies), s11_db=s11.tolist(), s21_db=s21.tolist(),
                  near_crosstalk_db=near.tolist(), far_crosstalk_db=far.tolist(),
                  modeled_section_ohm=section_values)
    if paired:
        traces["mode_conversion_db"] = common.tolist()
        traces["limiting_skew_ps"] = dict(s21=at_s21, mode_conversion=at_common, far_crosstalk=at_far)
        traces["skew_interval_ps"] = list(bounds)
    return metrics, traces


def decoupling(route, frequencies):
    """Small-signal load impedance with a remote source and local series RLC branch."""
    w = 2 * np.pi * frequencies
    rs, ls = route["source_mohm"] * .001, route["source_nh"] * 1e-9
    rc = (route["cap_esr_mohm"] + route["mount_mohm"]) * .001
    lc = (route["cap_esl_nh"] + route["mount_nh"]) * 1e-9
    cap = route["effective_uf"] * 1e-6
    if min(rs, ls, rc, lc, cap) <= 0:
        raise ValueError("The PDN circuit needs positive R, L and effective C")
    z_source = rs + 1j*w*ls
    z_local = rc + 1j*(w*lc - 1/(w*cap))
    z_load = np.abs(1 / (1/z_source + 1/z_local))
    return dict(peak_z_mohm=float(z_load.max() * 1000), mount_nh=route["mount_nh"],
                dc_drop_mv=route["step_a"] * route["source_mohm"]), dict(
        frequency_hz=frequencies.tolist(), load_impedance_mohm=(z_load * 1000).tolist(),
        model_si=dict(rs=rs, ls=ls, rc=rc, lc=lc, cap_f=cap))


def feed(route):
    rho = 1.724e-8 * (1 + .00393 * (route["copper_temp_c"] - 20.))
    ohm = 0.
    min_area = math.inf
    for length, width, thickness in route["runs_mm"]:
        if length <= 0 or width <= 0 or thickness <= 0:
            raise ValueError("Expected positive DC copper dimensions")
        area = width * thickness
        ohm += rho * .001 * length / (area * 1e-6)
        min_area = min(min_area, area)
    for via in route["via_banks"]:
        hole, wall = via["finished_hole_mm"], via["plating_mm"]
        if min(hole, wall, via["span_mm"], via["parallel"]) <= 0 or type(via["parallel"]) is not int:
            raise ValueError("Expected an actual positive plated via bank")
        area = via["parallel"] * math.pi * ((hole/2 + wall)**2 - (hole/2)**2)
        ohm += rho * .001 * via["span_mm"] / (area * 1e-6)
        min_area = min(min_area, area)
    current = route["current_a"]
    if not np.isfinite([current, ohm, min_area]).all() or min(current, rho, ohm) <= 0:
        raise ValueError("Expected a finite DC load and copper path")
    return dict(drop_mv=1000 * current * ohm, dissipated_mw=1000 * current**2 * ohm,
                hottest_section_a_mm2=current/min_area, resistance_mohm=1000*ohm), {}


def ordinary(route):
    load_pf = route["load_pf"] + route["length_mm"] * route["line_pf_per_mm"] + route["via_count"] * route["via_pf"]
    tau_ns = .001 * route["driver_ohm"] * load_pf
    flight_ns = .001 * route["length_mm"] * route["flight_ps_per_mm"]
    threshold = route.get("normalized_threshold", .65)
    if min(tau_ns, flight_ns) <= 0 or not 0 < threshold < 1:
        raise ValueError("Invalid ordinary signal load or threshold")
    return dict(edge_ns=math.hypot(route["source_edge_ns"], math.log(9)*tau_ns),
                threshold_ns=flight_ns - tau_ns * math.log1p(-threshold)), {}


def score(metrics, limits):
    """Apply each declared bound independently, and then compare margin usage."""
    if not limits:
        raise ValueError("Electrical labels require a declared profile")
    issues, ratios = [], {}
    for field, spec in limits.items():
        if field not in metrics:
            raise ValueError(f"Missing electrical observation for {field}")
        value, limit = float(metrics[field]), float(spec["value"])
        sense = spec.get("sense", "max")
        if not np.isfinite([value, limit]).all() or sense not in ("min", "max"):
            raise ValueError(f"Invalid electrical bound for {field}")
        if (sense == "max" and value > limit) or (sense == "min" and value < limit):
            issues.append(field)
        if field.endswith("_db"):
            distance = (value - limit) * (1 if sense == "max" else -1)
            ratios[field] = float(10 ** (np.clip(distance, -160, 160)/20))
        elif limit > 0:
            ratios[field] = value/limit if sense == "max" else limit/max(value, 1e-12)
        else:
            if not (limit == 0 and sense == "max"):
                raise ValueError(f"Non-dB limit for {field} must be positive or an exact zero maximum")
            ratios[field] = float(value > 0)
    binding = max(ratios, key=ratios.get)
    if "extra_signal_transitions" in metrics:
        ratios["excess transitions"] = .18 * metrics["extra_signal_transitions"]
    return dict(passes=not issues, failed=issues, margin_usage=ratios,
                binding_limit=binding, worst_limit_usage=ratios[binding],
                cost=float(np.mean(list(ratios.values()))))


def preflight(route):
    """Gate exact delay and geometry budgets before an impedance or coupling solve."""
    if route["kind"] in ("rf", "pair"):
        known = signal_geometry(route)
    elif route["kind"] == "decoupling":
        known = dict(mount_nh=route["mount_nh"], dc_drop_mv=route["step_a"]*route["source_mohm"])
    elif route["kind"] == "power":
        known, _ = feed(route)
    elif route["kind"] == "ordinary":
        known, _ = ordinary(route)
    else:
        raise ValueError(f'Unknown electrical role {route["kind"]}')
    limits = {key: spec for key, spec in route["limits"].items() if key in known}
    result = score(known, limits) if limits else dict(passes=True, failed=[], margin_usage={},
                                                      binding_limit=None, worst_limit_usage=None, cost=0.)
    return result | {"checked": sorted(limits), "remaining": sorted(set(route["limits"]) - set(limits))}


def evaluate(route):
    kind = route["kind"]
    if kind in ("pair", "rf", "decoupling"):
        low, high = route["frequency_hz"]
        count = route.get("sample_count", 37)
        if not np.isfinite([low, high]).all() or not 0 < low < high or count < 9:
            raise ValueError("Invalid simulated frequency sweep")
        f = np.geomspace(low, high, count) if kind == "decoupling" else np.linspace(low, high, count)
        metrics, traces = decoupling(route, f) if kind == "decoupling" else signal(route, f)
    elif kind == "power":
        metrics, traces = feed(route)
    elif kind == "ordinary":
        metrics, traces = ordinary(route)
    else:
        raise ValueError(f"Unknown electrical role {kind}")
    return score(metrics, route["limits"]) | dict(kind=kind, metrics=metrics, response=traces)
