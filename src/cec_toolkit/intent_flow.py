"""Compile declared closed DC circuits to physical, weighted terminal banks.

Ratings constrain scenarios. The only currents injected are the named loop
allocations. A series device carries the sum of all branches using its link.
"""

from collections import defaultdict
import math


def require(condition, message):
    if not condition:
        raise ValueError(message)


def fields(value, allowed, where):
    require(isinstance(value, dict), f"{where} must be an object")
    extra = value.keys() - set(allowed.split())
    require(not extra, f"Unknown {where} fields {sorted(extra)}")


def number(value, where, *, positive=False):
    require(
        type(value) in (float, int)
        and math.isfinite(value)
        and (value > 0 if positive else value >= 0),
        f"Invalid {where}",
    )
    return float(value)


def names(value, where):
    require(
        isinstance(value, list)
        and value
        and all(isinstance(n, str) and n.strip() for n in value)
        and len(set(value)) == len(value),
        f"Expected distinct names in {where}",
    )
    return value


def _bank(bank):
    return tuple(sorted(p["uuid"] for p in bank))


def _device(bank):
    refs = {p["ref"] for p in bank}
    require(len(refs) == 1, "Each current bank must belong to one component")
    return next(iter(refs))


def _topology(data, paths):
    loops = data.get("circuits")
    require(isinstance(loops, dict) and loops, "Transport requires named, closed circuits")
    used, devices, links, sources = set(), {}, {}, {}
    for name, loop in loops.items():
        fields(loop, "out back max_A external_load external_source max_loop_drop_mV", name)
        if "max_loop_drop_mV" in loop:
            number(loop["max_loop_drop_mV"], name + ".max_loop_drop_mV")
        number(loop.get("max_A"), name + ".max_A", positive=True)
        out = names(loop.get("out"), name + ".out")
        back = names(loop.get("back"), name + ".back")
        legs = out + back
        for key in legs:
            require(
                key in paths and paths[key]["role"] == ("power" if key in out else "return"),
                f"Wrong or missing transport role for {name}/{key}",
            )
        require(
            len({paths[key]["net"] for key in legs}) == len(legs),
            "Repeated net in the same DC loop " + name,
        )
        used.update(legs)
        sources[name] = _device(paths[out[0]]["source"])
        links[name] = []
        for i, key in enumerate(legs):
            sink = paths[key]["sink"]
            start = paths[legs[(i + 1) % len(legs)]]["source"]
            ref = _device(sink)
            if i == len(out) - 1 and "external_load" in loop:
                expected = names(loop["external_load"], name + ".external_load")
                require(
                    expected == [ref, _device(start)], f"Wrong external load terminals at {name}"
                )
            elif i == len(legs) - 1 and "external_source" in loop:
                # Name both external pairs positive first. At the source the
                # walk arrives on the return leg and leaves on the positive.
                expected = names(loop["external_source"], name + ".external_source")
                require(
                    expected == [_device(start), ref], f"Wrong external source terminals at {name}"
                )
            else:
                require(ref == _device(start), f"Open equipment chain at {name}/{key}")
            # Output load and supply close externally at their own connectors.
            if i in (len(out) - 1, len(legs) - 1):
                continue
            pair = (_bank(sink), _bank(start))
            require(
                devices.setdefault(ref, pair) == pair,
                f"Multiple series paths on {ref} require a device model",
            )
            links[name].append(ref)
    require(used == set(paths), "Every transport connection needs an operating circuit")
    resistances = data.get("series_ohm", {})
    require(
        isinstance(resistances, dict) and set(resistances) == set(devices),
        "Supply exactly one series resistance per intermediate device, including explicit ideal links",
    )
    for ref, ohm in resistances.items():
        number(ohm, ref + ".series_ohm")
    source_limits = data.get("source_limits_A")
    require(
        isinstance(source_limits, dict) and set(source_limits) == set(sources.values()),
        "A total supply limit is required for each source connector",
    )
    for key, cap in source_limits.items():
        number(cap, key + ".source_limit_A", positive=True)
    return loops, links, sources


def _electrodes(paths, currents):
    by_net = defaultdict(list)
    for key, row in paths.items():
        if currents[key] > 0:
            by_net[row["net"]].append((row, currents[key]))
    loads, endpoints = {}, {}
    for net, branches in by_net.items():
        loads[net] = math.fsum(amps for _, amps in branches)
        override = {}
        seen = set()
        for side, label in (("source", "src"), ("sink", "sink")):
            weighted = {}
            faces = {tuple(row.get(side + "_layers", ())) for row, _ in branches}
            require(len(faces) == 1, f"Mixed contact faces within {net}/{side}")
            layers = list(faces.pop())
            if layers:
                override[side + "_layers"] = layers
            for row, amps in branches:
                bank = row[side]
                ids = _bank(bank)
                if ids not in weighted:
                    require(
                        not seen.intersection(ids),
                        f"Overlapping or reversed terminal banks on {net}",
                    )
                    seen.update(ids)
                    weighted[ids] = dict(refs=[_device(bank)], pad_uuids=list(ids), amps=0.0)
                    if layers:
                        weighted[ids]["layers"] = layers
                weighted[ids]["amps"] += amps
            rows = list(weighted.values())
            require(
                math.isclose(math.fsum(r["amps"] for r in rows), loads[net], rel_tol=1e-10),
                f"Unbalanced {net} {side} current",
            )
            override[label + "_branches_A"] = rows
            override["refs_" + label] = sorted({r["refs"][0] for r in rows})
            override[side + "_pad_uuids"] = sorted(uid for bank in weighted for uid in bank)
        endpoints[net] = override
    return loads, endpoints


def compile_modes(data, bound):
    paths = {k: row for k, row in bound.items() if row["role"] in ("power", "return")}
    keys = {"circuits", "budgets", "source_limits_A", "series_ohm", "exclusive", "modes"}
    if not paths:
        require(not keys.intersection(data), "Operating modes require transport connections")
        return [], {}
    loops, links, sources = _topology(data, paths)
    budgets = data.get("budgets")
    require(
        isinstance(budgets, dict) and set(budgets) == {r["net"] for r in paths.values()},
        "Every power and return net needs an exact conductor budget",
    )
    caps = ("max_drop_mV", "max_terminal_drop_mV", "max_copper_W")
    for net, budget in budgets.items():
        fields(budget, "max_A " + " ".join(caps), net)
        number(budget.get("max_A"), net + ".max_A", positive=True)
        for name, value in budget.items():
            number(value, net + "." + name)
    cases = data.get("modes")
    require(isinstance(cases, dict) and cases, "Declare at least one operating mode")
    exclusive = data.get("exclusive", [])
    require(isinstance(exclusive, list), "exclusive must be a list of circuit groups")
    for group in exclusive:
        require(
            len(names(group, "exclusive")) >= 2 and set(group) <= loops.keys(),
            "Unknown or empty source exclusion group",
        )
    modes, allocations, exercised = [], {}, set()
    for name, case in cases.items():
        fields(case, "currents_A grid_mm rise_limit_K linear boundary component_power", name)
        amps = case.get("currents_A")
        require(
            isinstance(amps, dict) and set(amps) == set(loops),
            f"{name} must allocate every circuit, including explicit zeroes",
        )
        branch = dict.fromkeys(paths, 0.0)
        series = defaultdict(float)
        supply = defaultdict(float)
        for key, loop in loops.items():
            current = number(amps[key], name + "/" + key)
            require(current <= loop["max_A"] + 1e-10, f"Circuit limit exceeded {name}/{key}")
            if current > 0:
                exercised.add(key)
            for leg in loop["out"] + loop["back"]:
                branch[leg] += current
            for ref in links[key]:
                series[ref] += current
            supply[sources[key]] += current
        for group in exclusive:
            require(
                sum(amps[key] > 0 for key in group) <= 1,
                f"Mutually exclusive circuits active in {name}: {group}",
            )
        for ref, load in supply.items():
            require(
                load <= data["source_limits_A"][ref] + 1e-10, f"Source limit exceeded {name}/{ref}"
            )
        loads, endpoints = _electrodes(paths, branch)
        require(loads, f"No closed DC path loaded in {name}")
        for net, value in loads.items():
            require(
                value <= budgets[net]["max_A"] + 1e-10, f"Conductor limit exceeded {name}/{net}"
            )
        power = case.get("component_power", {})
        require(
            isinstance(power, dict) and not set(power).intersection(series),
            f"Duplicate series loss or invalid component load in {name}",
        )
        series_W = {ref: value**2 * data["series_ohm"][ref] for ref, value in series.items()}
        boundary = case.get("boundary")
        fields(
            boundary,
            "ambient h_eff additional_h_W_m2K stackup_oz dielectric_mm t_plating_um "
            "chassis_refs g_chassis_W_per_K g_mount_W_per_K t_chassis",
            name + ".boundary",
        )
        require(
            type(boundary.get("ambient")) in (int, float) and math.isfinite(boundary["ambient"]),
            "Explicit finite ambient required",
        )
        number(boundary.get("t_plating_um"), "t_plating_um", positive=True)
        linear = case.get("linear", False)
        require(
            type(linear) is bool and ("h_eff" in boundary) == linear,
            "Specify h_eff exactly for linear modes",
        )
        if linear:
            number(boundary["h_eff"], "h_eff", positive=True)
        scenario = dict(
            boundary,
            net_currents=loads,
            src_sink_override=endpoints,
            component_power={**power, **series_W},
        )
        from cec_thermal_validation import scenario_inputs

        scenario_inputs(scenario, linear=linear)
        mode = dict(
            id=name,
            linear=linear,
            scenario=scenario,
            grid_mm=number(case.get("grid_mm"), "grid_mm", positive=True),
            rise_limit_K=number(case.get("rise_limit_K"), "rise_limit_K", positive=True),
        )
        for key in caps:
            mode[key] = {net: budgets[net][key] for net in loads if key in budgets[net]}
        modes.append(mode)
        allocations[name] = dict(
            connections_A=branch,
            nets_A=loads,
            source_draw_A=dict(supply),
            series_W=series_W,
            series_mV={
                ref: 1000 * value * data["series_ohm"][ref] for ref, value in series.items()
            },
            series_devices=links,
            circuits_A=amps,
        )
    require(exercised == set(loops), "At least one circuit is never exercised")
    return modes, allocations
