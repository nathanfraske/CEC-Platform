"""Measure routed bus timing, solve shared-reference phase windows and author native tuning copper."""

import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
import math
from pathlib import Path

import numpy as np
from scipy.optimize import linprog

from cec_bus_routing import NativeFlight, corners
from cec_meander import reserve_guard

EPS = 1e-7


def interval(value, label):
    if len(value) != 2 or not all(math.isfinite(n) for n in value) or value[0] > value[1]:
        raise ValueError(f"{label} must be a finite [lower, upper] interval")
    return tuple(value)


def validate(p):
    if p.get("format") != "cec-bus-profile-1" or not p.get("channels") or not p.get("groups"):
        raise ValueError("Expected cec-bus-profile-1 with named channels and groups")
    names, touches, group_names = set(p["channels"]), defaultdict(set), set()
    for name, c in p["channels"].items():
        bounds = interval(c.get("shift_ps", [0, 0]), name + ".shift_ps")
        if not bounds[0] <= 0 <= bounds[1]:
            raise ValueError(f"{name}: include the current board (zero) in its shift range")
        if (
            not math.isfinite(c["target_ohm"])
            or c["target_ohm"] <= 0
            or not math.isfinite(c.get("change_cost", 1))
            or c.get("change_cost", 1) <= 0
        ):
            raise ValueError(f"{name}: impedance and change cost must be positive")
        if len(c["legs"]) not in (1, 2) or len({leg["net"] for leg in c["legs"]}) != len(c["legs"]):
            raise ValueError(f"{name}: provide one leg or two distinct physical legs")
        if len(c["legs"]) == 2 and (not math.isfinite(c["pair_skew_ps"]) or c["pair_skew_ps"] < 0):
            raise ValueError(f"{name}: specify a nonnegative P/N skew limit")
        for leg in c["legs"]:
            touches[leg["net"]].add(name)
            for s in ("source", "sink"):
                if "." not in leg[s]:
                    raise ValueError(f"{name}: use footprint.pad for {s}")
                corners(leg.get(s + "_ps", 0))
    for net, keys in touches.items():
        if len(keys) > 1 and any(
            p["channels"][name].get("shift_ps", [0, 0]) != [0, 0] for name in keys
        ):
            raise ValueError(
                f"Multiple taps use {net}; keep these paths fixed until their common trunk is modeled"
            )
    for g in p["groups"]:
        if g["name"] in group_names or g["reference"] not in names or not g["members"]:
            raise ValueError(f"Invalid or duplicate group {g['name']}")
        group_names.add(g["name"])
        members = set()
        for m in g["members"]:
            name = m if isinstance(m, str) else m["channel"]
            if name not in names or name == g["reference"] or name in members:
                raise ValueError(f"{g['name']}: invalid or duplicate member {name}")
            members.add(name)
            interval(
                g["window_ps"] if isinstance(m, str) else m.get("window_ps", g["window_ps"]),
                "window_ps",
            )


def measured_channels(native, profile):
    out, traces = {}, {}
    for name, cfg in profile["channels"].items():
        legs, ids = zip(*(native.trace(decl) for decl in cfg["legs"]))
        traces[name] = ids
        good = all(leg["status"] == "ok" for leg in legs)
        chan = dict(legs=legs, status="ok" if good else "unresolved")
        if good:
            chan["arrival_ps"] = [
                sum(leg["arrival_ps"][i] for leg in legs) / len(legs) for i in range(3)
            ]
            if len(legs) == 2:
                p, n = [leg["arrival_ps"] for leg in legs]
                skew = [p[0] - n[2], p[1] - n[1], p[2] - n[0]]
                chan["p_minus_n_ps"] = skew
                chan["pair_within"] = max(abs(skew[0]), abs(skew[2])) <= cfg["pair_skew_ps"] + EPS
        out[name] = chan
    return out, traces


def constraints(profile, channels):
    rows = []
    for group in profile["groups"]:
        ref = group["reference"]
        for spec in group["members"]:
            member = spec if isinstance(spec, str) else spec["channel"]
            window = (
                group["window_ps"]
                if isinstance(spec, str)
                else spec.get("window_ps", group["window_ps"])
            )
            row = dict(group=group["name"], member=member, reference=ref, window_ps=window)
            if all(channels[n]["status"] == "ok" for n in (member, ref)):
                m, r = (channels[n]["arrival_ps"] for n in (member, ref))
                off = [m[0] - r[2], m[1] - r[1], m[2] - r[0]]
                # Bounds on (added member delay - added reference delay).
                d = [window[0] - off[0], window[1] - off[2]]
                row.update(
                    offset_ps=off,
                    required_relative_shift_ps=d,
                    status="within" if d[0] <= EPS and d[1] >= -EPS else "exceeds",
                )
            else:
                row["status"] = "unresolved"
            rows.append(row)
    return rows


def reference_window(group, rows, channels):
    """Intersect robust independently adjustable member windows for one shared reference."""
    ref = group["reference"]
    lo, hi = channels[ref].get("shift_ps", [0, 0])
    intrinsic = []
    missing = []
    for row in rows:
        name = row["member"]
        if row["status"] == "unresolved":
            missing.append(name)
            continue
        a, b = row["required_relative_shift_ps"]
        if a > b + EPS:
            intrinsic.append(name)
        mlo, mhi = channels[name].get("shift_ps", [0, 0])
        lo, hi = max(lo, mlo - b), min(hi, mhi - a)
    feasible = not intrinsic and not missing and lo <= hi + EPS
    return dict(
        group=group["name"],
        reference=ref,
        feasible=feasible,
        feasible_reference_shift_ps=[lo, max(lo, hi)] if feasible else None,
        incompatible_package_windows=intrinsic,
        unresolved=missing,
    )


def solve(profile, rows):
    """First minimize the worst budget excess, then minimize weighted absolute phase changes."""
    channels = profile["channels"]
    names = list(channels)
    idx = {name: i for i, name in enumerate(names)}
    n = len(names)
    # Variables are channel shifts, their absolute values, and uniform worst excess.
    A, B = [], []
    for row in rows:
        if row["status"] == "unresolved":
            continue
        i, j = idx[row["member"]], idx[row["reference"]]
        low, high = row["required_relative_shift_ps"]
        for sign, bound in ((1, high), (-1, -low)):
            eq = np.zeros(2 * n + 1)
            eq[i], eq[j], eq[-1] = sign, -sign, -1
            A.append(eq)
            B.append(bound)
    for i in range(n):
        for sign in (1, -1):
            eq = np.zeros(2 * n + 1)
            eq[i], eq[i + n] = sign, -1
            A.append(eq)
            B.append(0)
    bounds = [tuple(channels[k].get("shift_ps", [0, 0])) for k in names] + [(0, None)] * (n + 1)
    cost = np.zeros(2 * n + 1)
    cost[-1] = 1
    first = linprog(cost, A_ub=A, b_ub=B, bounds=bounds, method="highs")
    if not first.success:
        raise ValueError(first.message)
    worst = max(0.0, float(first.x[-1]))
    bounds[-1] = (0, worst + 1e-9)
    cost[-1] = 0
    cost[n : 2 * n] = [channels[k].get("change_cost", 1) for k in names]
    second = linprog(cost, A_ub=A, b_ub=B, bounds=bounds, method="highs")
    if not second.success:
        raise ValueError(second.message)
    shifts = {k: float(second.x[i]) for i, k in enumerate(names)}
    for row in rows:
        if row["status"] != "unresolved":
            change = shifts[row["member"]] - shifts[row["reference"]]
            p = [x + change for x in row["offset_ps"]]
            row.update(
                planned_offset_ps=p,
                planned_excess_ps=max(0.0, row["window_ps"][0] - p[0], p[2] - row["window_ps"][1]),
            )
    return dict(
        minimum_worst_excess_ps=worst,
        weighted_absolute_change=float(second.fun),
        channel_shift_ps=shifts,
    )


def analyze(board, profile, sections):
    validate(profile)
    native = NativeFlight(board, profile, sections)
    channels, traces = measured_channels(native, profile)
    rows = constraints(profile, channels)
    guard = reserve_guard(channels, rows, profile)
    effective = {}
    for name, cfg in profile["channels"].items():
        lo, hi = cfg.get("shift_ps", [0, 0])
        measured = channels[name]
        if measured["status"] == "ok":
            for leg in measured["legs"]:
                floor = leg["obstacle_free_lower_bound_ps"] - leg["board_ps"]
                lo = max(lo, min(0.0, floor))
        measured["effective_shift_ps"] = [lo, hi]
        effective[name] = dict(cfg, shift_ps=[lo, hi])
    plan = solve(dict(profile, channels=effective), rows)
    groups = [
        reference_window(g, [r for r in rows if r["group"] == g["name"]], effective)
        for g in profile["groups"]
    ]
    complete = all(r["status"] != "unresolved" for r in rows)
    pairs_ok = all(c.get("pair_within", True) for c in channels.values())
    nominal = (
        complete
        and all(c["status"] == "ok" for c in channels.values())
        and pairs_ok
        and plan["minimum_worst_excess_ps"] <= EPS
    )
    guard["predicted_feasible"] = None
    if not any(guard[k] for k in ("unresolved_nets", "fold_gap_review", "multiple_neighbor_review")):
        guarded_rows = []
        for row in rows:
            extra = sum(guard["per_channel_erosion_ps"][row[key]] for key in ("member", "reference"))
            lo, hi = row["required_relative_shift_ps"]
            start, end = row["window_ps"]
            guarded_rows.append(dict(
                row, required_relative_shift_ps=[lo + extra, hi - extra],
                window_ps=[start + extra, end - extra],
            ))
        guard["plan_at_current_coupling"] = solve(dict(profile, channels=effective), guarded_rows)
        guard["predicted_feasible"] = (
            all(p["remaining_ps"] >= -EPS for p in guard["pairs"])
            and guard["plan_at_current_coupling"]["minimum_worst_excess_ps"] <= EPS
        )
    report = dict(
        format="cec-bus-timing-1",
        native_sha256=native.tag,
        units="ps, mm, ohm",
        layer_depth_mm=native.depths,
        barrel_ps_per_mm=native.barrel_rate,
        channels=channels,
        self_coupling=guard,
        comparisons=rows,
        reference_windows=groups,
        counts=dict(Counter(r["status"] for r in rows)),
        plan=plan,
        all_paths_measured=all(c["status"] == "ok" for c in channels.values()),
        nominal_closure_possible=nominal,
        modeled_closure_possible=nominal and guard["predicted_feasible"] is True,
    )
    return report, native, traces


def json_out(path, obj):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(json.dumps(obj, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    cmd = p.add_subparsers(dest="operation", required=True)
    for name in ("plan", "allocate", "geometry", "spine"):
        q = cmd.add_parser(name)
        q.add_argument("board", type=Path)
        q.add_argument("profile", type=Path)
        q.add_argument("sections", type=Path, help="cec-pcb hf-channel synthesize result")
        if name == "geometry":
            q.add_argument("guides", type=Path)
            q.add_argument("--output", type=Path, required=True)
        elif name == "plan":
            q.add_argument("--output", type=Path, required=True)
        else:
            q.add_argument("guides" if name == "spine" else "corridors", type=Path)
            if name == "spine":
                q.add_argument("--keep-draft", action="store_true", help="Keep the complete private board and timing reports when native DRC finds outstanding work")
            q.add_argument("--output-dir", type=Path, required=True)
            q.add_argument(
                "--drc",
                action="store_true",
                help="Write the native all-severity KiCad geometry and open-item report alongside the candidate",
            )
    a = p.parse_args()
    profile, sections = [
        json.loads(path.read_text(encoding="utf-8")) for path in (a.profile, a.sections)
    ]
    report, native, traces = analyze(a.board, profile, sections)
    report.update(
        profile_sha256=sha256(a.profile.read_bytes()).hexdigest(),
        sections_sha256=sha256(a.sections.read_bytes()).hexdigest(),
    )
    if a.operation == "plan":
        json_out(a.output, report)
        checked = len(report["comparisons"])
        print(
            f"{report['counts'].get('within', 0)}/{checked} comparisons within budget. Report: {a.output}"
        )
        guard = report["self_coupling"]
        print(
            f"Close same-net runs on {guard['legs_with_close_spans']} legs. "
            f"{len(guard['unresolved_nets'])} unresolved legs and "
            f"{len(guard['negative_reserve'])} negative screened reserves."
        )
    elif a.operation in ("geometry", "spine"):
        from cec_bus_geometry import geometry, project_hashes, validate_guides

        config = json.loads(a.guides.read_text())
        validate_guides(config, profile, native)
        if a.operation == "geometry":
            measurements = geometry(profile, report, native, traces, config)
            measurements.update(project_hashes(native.board))
            measurements["guides_sha256"] = sha256(a.guides.read_bytes()).hexdigest()
            json_out(a.output, measurements)
            print(
                f"{len(measurements['legs'])} native legs and {len(measurements['guides'])} route guides measured. Report: {a.output}"
            )
        else:
            from cec_bus_spine import write_spines

            write_spines(
                a.board, profile, sections, a.guides, a.output_dir, report, native, traces, a.drc, a.keep_draft
            )
            print(f"Ordered spine and native verification: {a.output_dir}")
    else:
        from cec_bus_corridors import allocate

        allocate(
            a.board,
            profile,
            sections,
            a.corridors,
            a.output_dir,
            report,
            native,
            traces,
            run_drc=a.drc,
        )
        allocation = json.loads((a.output_dir / "allocation.json").read_text())
        counts = allocation["after_counts"]
        print(
            f"{len(allocation['selected'])} channels edited. {counts.get('within', 0)}/{sum(counts.values())} comparisons within budget. Candidate: {a.output_dir}"
        )


if __name__ == "__main__":
    main()
