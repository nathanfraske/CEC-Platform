"""Independent early, nominal and late arrival bounds at a socket and populated devices."""

from math import isfinite
from statistics import fmean


def scalar(value, *, positive=False):
    if (
        type(value) not in (float, int)
        or not isfinite(value)
        or value < 0
        or (positive and not value)
    ):
        raise ValueError(
            "Expected a finite " + ("positive" if positive else "nonnegative") + " value"
        )
    return value


def interval(x):
    if type(x) in (float, int):
        x = [x] * 3
    if not isinstance(x, list) or len(x) != 3 or list(map(scalar, x)) != sorted(x):
        raise ValueError("Expected ordered early, nominal, late delays")
    return x


def difference(a, b):
    return [x - y for x, y in zip(a, b[::-1])]


def mean(times):
    return [fmean(c) for c in zip(*times)]


def margin(value, limit):
    return limit - max(map(abs, value))


def validate(p):
    if p["format"] != "cec.bus-physics.v1" or not p["basis"].strip():
        raise ValueError("Expected cec.bus-physics.v1 with engineering basis")
    supported = {
        "format",
        "basis",
        "legs",
        "clocks",
        "lanes",
        "ranks",
        "pair_limit_ps",
        "ck_window_ps",
        "sections",
        "layer_depth_mm",
        "barrel_ps_per_mm",
        "layout",
        "patches",
        "transients",
        "board_sha256",
    }
    if p.keys() - supported:
        raise ValueError("Unknown bus settings " + str(sorted(p.keys() - supported)))
    if (
        len(p.get("transients", {})) > 64
        or len(p.get("patches", {})) > 12
        or len(p.get("ranks", {})) > 16
    ):
        raise ValueError("Case budget exceeded. Split this study.")
    layout = p["layout"]
    if not isinstance(layout.get("survey_other_pairs", True), bool):
        raise ValueError("Expected boolean survey_other_pairs")
    for layer, faces in layout["references"].items():
        if (
            not isinstance(faces, list)
            or not faces
            or layer in faces
            or len(set(faces)) != len(faces)
        ):
            raise ValueError("Expected distinct adjacent reference candidates")
    for section in p["sections"]:
        scalar(section["ohm"], positive=True)
        scalar(section["ps_per_mm"], positive=True)
    interval_limits = p["ck_window_ps"]
    if len(interval_limits) != 2 or scalar(interval_limits[0]) >= scalar(interval_limits[1]):
        raise ValueError("Invalid CK minus DQS window")
    scalar(p["pair_limit_ps"], positive=True)
    if not p["clocks"] or not p["lanes"] or len(p["legs"]) > 256:
        raise ValueError("Declare clocks and lanes with up to 256 legs")
    used = []
    for name, pair in p["clocks"].items():
        if not name or not isinstance(pair, list) or len(pair) != 2:
            raise ValueError("Expected a P,N clock")
        used.extend(pair)
    ids = set()
    for lane in p["lanes"]:
        if (
            not lane["id"]
            or lane["id"] in ids
            or not isinstance(lane["dqs"], list)
            or len(lane["dqs"]) != 2
            or not isinstance(lane["dq"], list)
            or len(lane["dq"]) != 8
        ):
            raise ValueError("Expected a unique byte lane, P,N strobe, eight DQ and one DM")
        ids.add(lane["id"])
        used.extend([*lane["dqs"], *lane["dq"], lane["dm"]])
        scalar(lane["limit_ps"], positive=True)
        scalar(lane["socket_allowance_ps"])
    if set(p["legs"]) != set(used) or len(used) != len(set(used)):
        raise ValueError("Every timed leg must have exactly one role")
    for leg in p["legs"].values():
        if set(leg) - {
            "source",
            "sink",
            "source_layer",
            "sink_layer",
            "package_ps",
            "target_ohm",
            "uncertainty_ps",
        }:
            raise ValueError("Unknown leg field or duplicate package/module term")
        interval(leg["package_ps"])
        scalar(leg["target_ohm"], positive=True)
        scalar(leg["uncertainty_ps"])
    for rank, devices in p.get("ranks", {}).items():
        if not rank or not isinstance(devices, list) or len(devices) > 128:
            raise ValueError("Invalid rank inventory")
        for dev in devices:
            if dev["lane"] not in ids or dev["clock"] not in p["clocks"] or not dev["device"]:
                raise ValueError("Unknown device, clock or lane")
            for t in dev.get("flight_ps", {}).values():
                interval(t)
        if len({(d["device"], d["lane"]) for d in devices}) != len(devices):
            raise ValueError("Duplicate device byte in rank")


def arrivals(p, measured):
    result = {}
    for net, row in measured.items():
        if row["status"] == "ok":
            err = p["legs"][net]["uncertainty_ps"]
            result[net] = [a + b for a, b in zip(row["arrival_ps"], [-err, 0, err])]
    return result


def pair_result(pair, times, limit):
    if not all(n in times for n in pair):
        return dict(status="unmeasured", nets=pair)
    legs = [times[n] for n in pair]
    skew = difference(*legs)
    return dict(
        status="bounded",
        nets=pair,
        mean_ps=mean(legs),
        p_minus_n_ps=skew,
        pair_reserve_ps=margin(skew, limit),
    )


def data_result(lane, times, dqs, installed=False):
    rows = []
    for net in [*lane["dq"], lane["dm"]]:
        if net not in times or "mean_ps" not in dqs:
            rows.append(dict(net=net, status="unmeasured"))
            continue
        skew = difference(times[net], dqs["mean_ps"])
        # An installed raw-card path replaces the socket allowance.
        allowance = 0 if installed else lane["socket_allowance_ps"]
        rows.append(
            dict(
                net=net,
                status="bounded",
                data_minus_dqs_ps=skew,
                base_reserve_ps=margin(skew, lane["limit_ps"]) - allowance,
            )
        )
    return rows


def sensitivities(p, timing, results, issues):
    """Apply a single change to a base bound. Never stack competing line models."""

    def scenario(net, interval_ps, limit, base, key, change):
        candidates = []
        for name, run in results["transients"].items():
            if run["status"] != "sensitivity" or key not in run["relative"]:
                continue
            row = run["relative"][key]
            delta = row[change]
            error = 2 * run["max_delta_ps"]
            candidates.append(
                dict(
                    case=name,
                    direction=run["direction"],
                    signed_change_ps=delta,
                    signed_reserve_ps=margin([v + delta for v in interval_ps], limit) - error,
                    guarded_reserve_ps=base - row["absolute_erosion_ps"],
                )
            )
        if not candidates:
            return None
        worst = min(candidates, key=lambda x: x["guarded_reserve_ps"])
        if worst["guarded_reserve_ps"] < 0:
            issues.append(dict(type="bus_timing_hold", net=net, reason="scenario_erosion", **worst))
        return dict(cases=candidates, worst_guarded_ps=worst["guarded_reserve_ps"])

    for lane in p["lanes"]:
        group = timing["lanes"][lane["id"]]
        strobe = group["strobe"]
        if "p_minus_n_ps" not in strobe:
            continue
        strobe["sensitivity"] = scenario(
            lane["dqs"][0],
            strobe["p_minus_n_ps"],
            p["pair_limit_ps"],
            strobe["pair_reserve_ps"],
            "/".join(lane["dqs"]),
            "p_minus_n_change_ps",
        )
        for bit in group["data"]:
            if "base_reserve_ps" in bit:
                bit["sensitivity"] = scenario(
                    bit["net"],
                    bit["data_minus_dqs_ps"],
                    lane["limit_ps"] - lane["socket_allowance_ps"],
                    bit["base_reserve_ps"],
                    bit["net"],
                    "data_minus_strobe_change_ps",
                )
        # No byte-wide scalar if a declared case failed, a transition was not
        # exercised, a fold is unresolved or the strobe itself lacks budget.
        covered = results["coverage"]["byte_edges"][lane["id"]]
        failed = any(
            r["status"] != "sensitivity"
            and set(p["transients"][name]["ports"]).intersection(lane["dqs"])
            for name, r in results["transients"].items()
        )
        if (
            not covered["missing"]
            and not failed
            and not group["fold_holds"]
            and strobe["sensitivity"]
            and strobe["sensitivity"]["worst_guarded_ps"] >= 0
            and all(b.get("sensitivity") for b in group["data"])
        ):
            group["corrected_byte_reserve_ps"] = min(
                b["sensitivity"]["worst_guarded_ps"] for b in group["data"]
            )


def budget(p, measured, issues):
    times = arrivals(p, measured)
    lo, hi = p["ck_window_ps"]

    def report(reason, net, **kw):
        issues.append(
            dict(type="bus_timing_hold", reason=reason, net=net, severity="blocking", **kw)
        )

    def pair(nets, t, **where):
        row = pair_result(nets, t, p["pair_limit_ps"])
        if row.get("pair_reserve_ps", 0) < 0:
            report("pair_limit", nets[0], **where)
        return row

    clocks = {name: pair(nets, times) for name, nets in p["clocks"].items()}
    lanes = {}
    for lane in p["lanes"]:
        ds = pair(lane["dqs"], times)
        rows = data_result(lane, times, ds)
        for row in rows:
            if row.get("base_reserve_ps", 0) < 0:
                report("socket_data_limit", row["net"])
        scenarios = {}
        for name, ck in clocks.items():
            if "mean_ps" in ck and "mean_ps" in ds:
                skew = difference(ck["mean_ps"], ds["mean_ps"])
                scenarios[name] = dict(
                    socket_ck_minus_dqs_ps=skew,
                    required_module_difference_ps=[lo - skew[0], hi - skew[2]],
                )
        limitations = {
            net: measured[net].get("self_coupling", {}).get("reason", "folds_unassessed")
            for net in [*lane["dqs"], *lane["dq"], lane["dm"]]
            if measured[net].get("self_coupling", {}).get("status")
            not in ("no_close_parallel_spans", "sensitivity")
        }
        for net in [*lane["dqs"], *lane["dq"], lane["dm"]]:
            if measured[net].get("access_sensitivity"):
                limitations[net] = "alternate_land_access"
        if limitations:
            report("folds_unresolved", lane["dqs"][0], affected=limitations)
        lanes[lane["id"]] = dict(
            strobe=ds,
            data=rows,
            clock_scenarios=scenarios,
            fold_holds=limitations,
            corrected_byte_reserve_ps=None,
        )
    devices = []
    if not p.get("ranks"):
        report("rank_map_required", next(iter(p["clocks"].values()))[0])
    for rank, inventory in p.get("ranks", {}).items():
        for lane in p["lanes"]:
            mapped = [d for d in inventory if d["lane"] == lane["id"]]
            if not mapped:
                report("device_map_required", lane["dqs"][0], rank=rank)
            for dev in mapped:
                where = dict(rank=rank, lane=lane["id"], device=dev["device"], clock=dev["clock"])
                ck = p["clocks"][dev["clock"]]
                required = set(ck + lane["dqs"] + lane["dq"] + [lane["dm"]])
                extra = dev.get("flight_ps", {})
                if extra.keys() - required:
                    raise ValueError("Module flight declared outside device byte")
                at = {
                    n: [x + y for x, y in zip(times[n], interval(extra[n]))]
                    for n in required & times.keys() & extra.keys()
                }
                missing = sorted(required - at.keys())
                if missing:
                    report("device_delays_missing", missing[0], missing=missing, **where)
                c = pair(ck, at, **where)
                s = pair(lane["dqs"], at, **where)
                row = dict(
                    **where,
                    missing=missing,
                    ck=c,
                    dqs=s,
                    data=data_result(lane, at, s, installed=True),
                    calibration="unmeasured",
                )
                if "mean_ps" in c and "mean_ps" in s:
                    skew = difference(c["mean_ps"], s["mean_ps"])
                    ok = lo <= skew[0] and skew[2] <= hi
                    row.update(
                        ck_minus_dqs_ps=skew,
                        calibration="within_window" if ok else "outside_window",
                    )
                    if not ok:
                        report("installed_ck_window", ck[0], **where)
                for datum in row["data"]:
                    if datum.get("base_reserve_ps", 0) < 0:
                        report("installed_data_limit", datum["net"], **where)
                devices.append(row)
    return dict(
        socket_clocks=clocks,
        lanes=lanes,
        devices=devices,
        scope="Independent flight bounds only. No training, eye, jitter or transient credit.",
    )
