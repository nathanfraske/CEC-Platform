"""Passive coupled ladders on ordered native stations. Linear sensitivities, never an eye mask."""

from collections import defaultdict
from math import ceil, isfinite

import numpy as np
from scipy.sparse import bmat, coo_matrix, diags
from scipy.sparse.linalg import splu
from scipy.special import ndtr

from .bus_budget import scalar

Z = 50.0  # Scale current state by Z. Capacitance in pF and inductance in nH.


def _bank(bank, segments, step, growth):
    from cec_hf_channel import Section
    from cec_multiconductor import extract

    ids = bank["uids"]
    if not (2 <= len(ids) <= 12 and len(set(ids)) == len(ids) and set(ids) <= segments.keys()):
        raise ValueError("unknown_or_duplicate_bank_stations")
    pieces = [segments[u] for u in ids]
    if not all(s["straight"] for _, _, s in pieces) or len({s["layer"] for _, _, s in pieces}) != 1:
        raise ValueError("bank_requires_coplanar_straights")
    first = pieces[0][-1]
    axis = np.subtract(first["b"], first["a"])
    axis = axis / np.linalg.norm(axis)
    normal = np.array([-axis[1], axis[0]])
    spans, edges = [], []
    for _, _, s in pieces:
        ends = np.array([s["a"], s["b"]]) - first["a"]
        x, y = ends @ axis, ends @ normal
        if abs(y[0] - y[1]) > 0.00001:
            raise ValueError("nonparallel_bank")
        w = s["width_mm"] + 2 * growth
        if w <= 0:
            raise ValueError("manufactured_width_vanished")
        edges.append((y.mean() - w / 2, y.mean() + w / 2))
        spans.append(x)
    start, stop = max(map(min, spans)), min(map(max, spans))
    length = stop - start
    if length <= 1e-5:
        raise ValueError("no_common_run")
    section = Section.from_json(bank["section"])
    height = sum(h for h, _ in section.below + section.above) + section.copper_mm
    if height <= 0 or (height * 4 + np.ptp(edges)) * (height * 3) / step**2 > 70000:
        raise ValueError("bank_field_budget")
    c, inductance = extract(section, tuple(edges), step_mm=step)
    for mat in (c, inductance):
        if not np.all(np.isfinite(mat)) or np.linalg.eigvalsh(mat).min() <= 0:
            raise ValueError("nonpassive_field")
    windows = []
    for (net, offset, s), x in zip(pieces, spans):
        rate = s["ps"] / abs(x[1] - x[0])
        pos = offset + min(abs(x[0] - start), abs(x[0] - stop)) * rate
        windows.append((net, pos, pos + length * rate, 1 if x[1] > x[0] else -1))
    return windows, c * length * 1e9, inductance * length * 1e6


class Ladder:
    """Oriented branches, nodal Maxwell capacitance and series partial inductance."""

    def __init__(self):
        self.count = 0
        self.ends = []
        self.c, self.l = defaultdict(float), defaultdict(float)

    def node(self):
        self.count += 1
        return self.count - 1

    def edge(self, a, b):
        self.ends.append((a, b))
        if len(self.ends) > 3500:
            raise ValueError("ladder_budget")
        return len(self.ends) - 1

    def line(self, node, ps, ohm, step):
        if ps < 1e-9:
            return node
        count = ceil(ps / step)
        for _ in range(count):
            nxt = self.node()
            k = self.edge(node, nxt)
            self.c[node, node] += ps / (2 * ohm * count)
            self.c[nxt, nxt] += ps / (2 * ohm * count)
            self.l[k, k] += ps * ohm / (1000 * count)
            node = nxt
        return node

    def bank(self, lines, c, inductance):
        for i, (nodes, branches, si) in enumerate(lines):
            for j, (other, indices, sj) in enumerate(lines):
                count = len(branches)
                for k, (a, b) in enumerate(zip(nodes, other)):
                    self.c[a, b] += c[i, j] / count * (0.5 if k in (0, count) else 1)
                for a, b in zip(branches, indices):
                    self.l[a, b] += inductance[i, j] * si * sj / count

    def solve(self, ports, loads, waves, dt):
        def matrix(values, n):
            r, c = zip(*values)
            return coo_matrix((list(values.values()), (r, c)), shape=(n, n)).tocsc()

        n, m = self.count, len(self.ends)
        inductance = matrix(self.l, m) * (1000 / Z)
        # Only mutually coupled parts need a dense positivity check. Each field
        # block was checked independently before assembly.
        r, s = zip(*self.ends)
        b = coo_matrix(
            (np.tile([-1.0, 1.0], m), (np.array([r, s]).T.ravel(), np.repeat(np.arange(m), 2))),
            shape=(n, m),
        ).tocsc()
        g = np.zeros(n)
        drives = np.zeros((n + m, len(ports) + 1))
        for j, (a, z) in enumerate(ports):
            driver, load, vt, cap = loads[j]
            g[a] += Z / driver
            g[z] += Z / load
            drives[a, j] += Z / driver
            drives[z, -1] += Z * vt / load
            self.c[z, z] += cap
        c = matrix(self.c, n) * Z
        mass = bmat([[c, None], [None, inductance]], format="csc")
        operator = bmat([[-diags(g), b], [-b.T, coo_matrix((m, m))]], format="csc")
        source = drives @ np.r_[waves[:, 0], 1.0]
        x = splu(-operator).solve(source)
        left = splu(2 / dt * mass - operator)
        right = 2 / dt * mass + operator
        watch = [z for _, z in ports]
        result = np.empty_like(waves)
        result[:, 0] = x[watch]
        for i in range(1, waves.shape[1]):
            old = source
            source = drives @ np.r_[waves[:, i], 1.0]
            x = left.solve(right @ x + source + old)
            result[:, i] = x[watch]
        if not np.isfinite(result).all():
            raise ValueError("nonfinite_response")
        return result


def build(p, routes, case, refine, control=False):
    launch = case.get("launch")
    step = scalar(case["cell_ps"], positive=True) / refine
    h = scalar(case["field_step_mm"], positive=True) / refine
    growth = case.get("edge_change_mm", 0.0)
    if not isfinite(growth) or not 0.001 <= h <= 0.08 or step < 0.05:
        raise ValueError("mesh_budget")
    segments, events, totals = {}, defaultdict(list), {}
    for net in case["ports"]:
        if net not in routes:
            raise ValueError("ordered_route_required:" + net)
        offset = 0.0
        for s in routes[net]:
            if s["layer"] == "barrel" and not control:
                if not launch:
                    raise ValueError("launch_model_required")
                events[net].append((offset, offset + s["ps"], "via", s))
            elif s["uid"]:
                segments[s["uid"]] = (net, offset, s)
            offset += s["ps"]
        totals[net] = offset
    banks = []
    if not control:
        if len(case["banks"]) > 64:
            raise ValueError("field_bank_budget")
        for bank in case["banks"]:
            windows, c, inductance = _bank(bank, segments, h, growth)
            count = ceil(max(stop - start for _, start, stop, _ in windows) / step)
            if count * len(windows) > 3500:
                raise ValueError("ladder_budget")
            lines = [None] * len(windows)
            banks.append((lines, c, inductance))
            for index, (net, start, stop, sign) in enumerate(windows):
                events[net].append((start, stop, "bank", (lines, index, sign, count)))
    model = Ladder()
    ports = []
    vias = {}
    for net, port in case["ports"].items():
        ohm = scalar(port["z_ohm"], positive=True)
        start = node = model.node()
        pos = 0.0
        for a, b, kind, ev in sorted(events[net], key=lambda e: e[:2]):
            if a < pos - 1e-6 or b > totals[net] + 1e-6:
                raise ValueError("overlapping_stations")
            node = model.line(node, a - pos, ohm, step)
            if kind == "bank":
                lines, index, sign, count = ev
                nodes = [node] + [model.node() for _ in range(count)]
                edges = [model.edge(u, v) for u, v in zip(nodes, nodes[1:])]
                lines[index] = (nodes[::sign], edges[::sign], sign)
                node = nodes[-1]
            else:
                # Keep the native barrel flight exactly once. Split excess pad C
                # between the two landings and place excess series L at mid-depth.
                inductance = scalar(launch["extra_nh"])
                pad = scalar(launch["pad_pf"])
                entry = node
                node = model.line(node, (b - a) / 2, ohm, step)
                if inductance:
                    nxt = model.node()
                    edge = model.edge(node, nxt)
                    vias[ev["uid"]] = edge
                    model.l[edge, edge] = inductance
                    node = nxt
                node = model.line(node, (b - a) / 2, ohm, step)
                for landing, stub in zip((entry, node), ev["stubs_mm"]):
                    model.c[landing, landing] += pad / 2
                    model.line(
                        landing,
                        stub * scalar(launch["stub_ps_per_mm"], positive=True),
                        scalar(launch["stub_ohm"], positive=True),
                        step,
                    )
            pos = b
        node = model.line(node, totals[net] - pos, ohm, step)
        if node == start:
            raise ValueError("zero_length_leg")
        ports.append((start, node) if case["direction"] == "write" else (node, start))
    for lines, c, inductance in banks:
        model.bank(lines, c, inductance)
    if not control and launch and launch.get("mutual_nh"):
        for u, v, m in launch["mutual_nh"]:
            if (
                u == v
                or u not in vias
                or v not in vias
                or not isfinite(m)
                or (vias[u], vias[v]) in model.l
            ):
                raise ValueError("bad_launch_mutual")
            model.l[vias[u], vias[v]] = model.l[vias[v], vias[u]] = m
        if (
            len(vias) > 128
            or np.linalg.eigvalsh(
                [[model.l[a, b] for b in vias.values()] for a in vias.values()]
            ).min()
            <= 0
        ):
            raise ValueError("nonpassive_launch")
    return model, ports


def crossing(t, v, sign):
    y = v * sign
    nz = np.flatnonzero(y)
    if not len(nz) or y[0] >= 0 or y[-1] <= 0:
        raise ValueError("missing_or_clipped_crossing")
    flips = np.flatnonzero(np.diff(np.sign(y[nz])))
    if len(flips) != 1:
        raise ValueError("receiver_recrossing")
    i, j = nz[flips[0]], nz[flips[0] + 1]
    if j - i > 2:
        raise ValueError("threshold_plateau")
    slope = (y[j] - y[i]) / (t[j] - t[i])
    return float(t[i] - y[i] / slope), float(slope)


def waveform(t, points):
    a = np.asarray(points, dtype=float)
    if (
        a.ndim != 2
        or a.shape[1] != 2
        or len(a) < 2
        or len(a) > 20000
        or not np.isfinite(a).all()
        or min(np.diff(a[:, 0])) <= 0
    ):
        raise ValueError("invalid_piecewise_waveform")
    return np.interp(t, *a.T)


def run(p, routes, case, refine):
    if case["direction"] not in ("read", "write") or not 1 <= len(case["ports"]) <= 14:
        raise ValueError("invalid_ports_or_direction")
    dt = scalar(case["dt_ps"], positive=True) / refine
    duration = scalar(case["duration_ps"], positive=True)
    if not 16 <= duration / dt <= 16000:
        raise ValueError("transient_sample_budget")
    t = np.arange(0, duration + dt / 2, dt)
    drives = []
    loads = []
    signs = []
    names = list(case["ports"])
    for net, port in case["ports"].items():
        sign = port["edge"]
        if type(sign) is not int or sign not in (-1, 0, 1):
            raise ValueError("invalid_edge")
        signs.append(sign)
        shifted = t - scalar(port["launch_ps"])
        if "waveform" in port:
            drive = waveform(shifted, port["waveform"])
            if not port.get("basis") or "rise_ps" in port:
                raise ValueError("waveform_requires_basis_and_no_duplicate_rise")
        elif sign:
            drive = ndtr(sign * shifted * 2.5631031311 / scalar(port["rise_ps"], positive=True))
        else:
            drive = np.full_like(t, scalar(port["quiet_v"]))
        drives.append(drive)
        loads.append(
            (
                scalar(port["source_ohm"], positive=True),
                scalar(port["odt_ohm"], positive=True),
                scalar(port["odt_v"]),
                scalar(port["load_pf"]),
            )
        )
    waves = np.array(drives)
    if not np.isfinite(waves).all():
        raise ValueError("invalid_drive")
    traces = []
    for control in (True, False):
        model, ports = build(p, routes, case, refine, control)
        traces.append(model.solve(ports, loads, waves, dt))
    baseline, loaded = traces
    ref = waveform(t, case["vref"])
    nominal = scalar(case["nominal_vref_v"])
    shifts = {}

    def observe(name, index, signals, refs):
        base, _ = crossing(t, signals[0] - refs[0], signs[index])
        actual, slope = crossing(t, signals[1] - refs[1], signs[index])
        shifts[name] = dict(
            control_ps=base, crossing_ps=actual, shift_ps=actual - base, slew_v_per_ns=slope * 1000
        )

    noise = {}
    pair_legs = {n for pair in p["clocks"].values() for n in pair}
    pair_legs.update(n for lane in p["lanes"] for n in lane["dqs"])
    for i, n in enumerate(names):
        if signs[i]:
            # Per-leg diagnostics use a fixed common midpoint. Only a single-ended
            # data receiver compares to VREF(t). The differential decision uses P-N.
            threshold = nominal if n in pair_legs else ref
            observe(n, i, (baseline[i], loaded[i]), (nominal, threshold))
        noise[n] = float(np.max(np.abs(loaded[i] - baseline[i])))
    common = {}
    for pair in case["pairs"]:
        if pair not in list(p["clocks"].values()) + [lane["dqs"] for lane in p["lanes"]] or not set(
            pair
        ) <= set(names):
            raise ValueError("unbound_differential_pair")
        i, j = map(names.index, pair)
        if not signs[i] or signs[i] != -signs[j]:
            raise ValueError("pair_needs_complementary_edges")
        name = "/".join(pair)
        observe(name, i, [v[i] - v[j] for v in traces], (0.0, 0.0))
        common[name] = float(
            np.max(np.abs((loaded[i] + loaded[j] - baseline[i] - baseline[j]) / 2))
        )
    if (pair_legs & set(names)) != {n for pair in case["pairs"] for n in pair}:
        raise ValueError("missing_differential_partner_or_observer")
    if not shifts:
        raise ValueError("switching_victim_required")
    return dict(
        edges=shifts,
        peak_voltage_change_v=noise,
        peak_common_mode_change_v=common,
        cells=len(model.ends),
        samples=len(t),
    )


def sweep(p, routes, case):
    if not case["basis"].strip():
        raise ValueError("missing_electrical_basis")
    a, b = [run(p, routes, case, r) for r in (1, 2)]
    err = max(
        abs(e[k] - a["edges"][n][k])
        for n, e in b["edges"].items()
        for k in ("control_ps", "crossing_ps", "shift_ps")
    )
    volts = max(
        abs(v - a[key][n])
        for key in ("peak_voltage_change_v", "peak_common_mode_change_v")
        for n, v in b[key].items()
    )
    ok = err <= scalar(case["tolerance_ps"], positive=True) and volts <= scalar(
        case["tolerance_v"], positive=True
    )
    result = dict(
        status="sensitivity" if ok else "mesh_disagreement",
        coarse=a,
        fine=b,
        basis=case["basis"],
        direction=case["direction"],
        max_delta_ps=err,
        max_delta_v=volts,
        scope="Selected uniform banks, linear source and ODT, ideal references. No distributed loss or eye qualification.",
    )
    if ok:
        signed = {}
        for pair in case["pairs"]:
            strobe = "/".join(pair)
            for lane in p["lanes"]:
                if lane["dqs"] != pair:
                    continue
                for name in [*lane["dq"], lane["dm"]]:
                    if name in b["edges"]:
                        dq = b["edges"][name]["shift_ps"]
                        ds = b["edges"][strobe]["shift_ps"]
                        signed[name] = dict(
                            data_minus_strobe_change_ps=dq - ds,
                            absolute_erosion_ps=abs(dq) + abs(ds) + 2 * err,
                        )
            pos, neg = [b["edges"][n]["shift_ps"] for n in pair]
            signed[strobe] = dict(
                p_minus_n_change_ps=pos - neg, absolute_erosion_ps=abs(pos) + abs(neg) + 2 * err
            )
        result["relative"] = signed
    return result
