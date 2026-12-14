"""Discover plausible omissions from native terminals, independently of declared nets."""

from collections import defaultdict
import re
import math


def frontiers(nets, intent):
    """Identify unbound physical interfaces without assigning device functions."""
    by_ref = defaultdict(list)
    for net, pads in nets.items():
        for pad in pads:
            by_ref[pad["ref"]].append((net, pad))
    connections = intent.get("connections", {})
    bound = {row["net"] for row in connections.values()}
    loops = {
        step
        for name, loop in intent.get("return_loops", {}).items()
        for step in loop.get("steps", [name])
        if isinstance(step, str)
    }
    open_scope = sorted(
        name
        for name, row in connections.items()
        if row.get("role") in ("clock", "differential", "signal") and name not in loops
    )
    interfaces = []
    for ref, entries in sorted(by_ref.items()):
        if not re.fullmatch(r"(?:J|CN|P)\d+", ref):
            continue
        omitted = sorted({n for n, _ in entries} - bound)
        if omitted:
            interfaces.append(
                dict(
                    ref=ref,
                    unbound=omitted,
                    action="Map external loads, mating contacts, discharge path, cable return and off-board protection.",
                )
            )
    rails = []
    for n, pads in sorted(nets.items()):
        if not re.search(r"(?:^|[/_.+-])(?:VCC|VDD|VSS|VTT|VIN|VREF|\d+V)\w*", n, re.I):
            continue
        caps = [p for p in pads if re.fullmatch(r"C\d+", p["ref"])]
        local = [
            pad
            for pad in caps
            if any(
                other != n and re.search(r"(?:^|[/_.-])(?:[ADP]?GND|VSS)\d*$", other, re.I)
                for other, _ in by_ref[pad["ref"]]
            )
        ]
        gaps = []
        for pad in pads:
            if not re.fullmatch(r"(?:U|IC|J|CN)\d+", pad["ref"]) or "xy_mm" not in pad:
                continue
            distances = [
                (math.dist(pad["xy_mm"], c["xy_mm"]), c["selector"]) for c in local if "xy_mm" in c
            ]
            if distances:
                distance, near = min(distances)
                gaps.append(dict(selector=pad["selector"], candidate=near, straight_mm=distance))
        rails.append(
            dict(
                net=n,
                terminal_count=len(pads),
                ground_cap_candidates=sorted({c["ref"] for c in local}),
                farthest=max(gaps, key=lambda g: g["straight_mm"]) if gaps else None,
                declared_roles=sorted(
                    {row["role"] for row in connections.values() if row["net"] == n}
                ),
                action="Check actual pin and capacitor loop, effective capacitance, rail impedance, droop and thermal modes.",
            )
        )
    return dict(
        signal_bindings_without_loop=open_scope,
        connector_candidates=interfaces,
        rail_candidates=rails,
        scope="Name and distance screening only. Population, connectivity and fitted values need independent evidence.",
    )


def discover(nets, intent=None, physics=None):
    """Name matches are questions. Only explicitly bound paths can answer them."""
    intent, physics = intent or {}, physics or {}
    signals = defaultdict(list)
    for name, row in intent.get("connections", {}).items():
        signals[row["net"]].append(name)
    declared_pairs = set()
    for lane in physics.get("lanes", []):
        declared_pairs.update(lane["dqs"])
    for pair in physics.get("clocks", {}).values():
        declared_pairs.update(pair)
    claimed = declared_pairs | {
        n for lane in physics.get("lanes", []) for n in [*lane["dq"], lane["dm"]]
    }
    findings = []

    def flag(kind, net, action, **details):
        findings.append(
            dict(
                kind=kind,
                net=net,
                terminals=[p["selector"] for p in nets.get(net, [])],
                action=action,
                **details,
            )
        )

    strobe = re.compile(r"(?:^|[/_.-])(?:[A-Z0-9]*DDR[0-9A-Z]*[_-]?)?DQS[_-]?\d*[_-]?[PN#]?$", re.I)
    data = re.compile(
        r"(?:^|[/_.-])(?:[A-Z0-9]*DDR[0-9A-Z]*[_-]?)?(?:DQ|DM|CK)[_-]?\d+([_-]?[PN#])?$", re.I
    )
    ref = re.compile(r"(?:^|[/_.-])(?:VREF(?:DQ|CA)?|VTT(?:REF)?)(?:$|[_./-])", re.I)
    timing = re.compile(
        r"(?:^|[/_.-])(?:CLK|MCLK|BCLK|SCLK|REFCLK|XTAL|OSC|CK|SYNC|STROBE)\d*(?:$|[_./-])", re.I
    )
    strobes = sorted(n for n in nets if strobe.search(n))
    families = {re.split("DQS", n.upper())[0] for n in strobes}
    pairs = []
    for net in sorted(nets):
        pads = nets[net]
        suffix = re.search(r"([_-])([PN])$", net)
        if suffix:
            partner = net[:-1] + ("N" if net[-1] == "P" else "P")
            if partner in nets and net[-1] == "P":
                pairs.append([net, partner])
                if sorted(p["ref"] for p in pads) != sorted(p["ref"] for p in nets[partner]):
                    flag(
                        "asymmetric_pair_loads",
                        net,
                        "Verify polarity, populated taps and package loads on both legs.",
                        mate=partner,
                    )
                if not all(n in signals or n in declared_pairs for n in (net, partner)):
                    flag(
                        "unbound_pair",
                        net,
                        "Declare both launches, branches, path skew and return.",
                        mate=partner,
                    )
        if net in strobes or (
            data.search(net) and re.split(r"DQ|DM|CK", net.upper())[0] in families
        ):
            if net not in claimed:
                flag(
                    "outside_byte_model",
                    net,
                    "Bind each clock, strobe, mask and data bit to its lane and rank.",
                )
            if len(pads) != 2:
                flag(
                    "multidrop_or_missing_terminal",
                    net,
                    "Inspect the populated topology and include each load and stub.",
                )
        if timing.search(net) and net not in signals and net not in claimed:
            flag(
                "clock_without_path",
                net,
                "Identify source, loads, timing and clock return current.",
            )
        if ref.search(net):
            flag(
                "shared_reference" if len(set(p["ref"] for p in pads)) > 2 else "reference",
                net,
                "Check source impedance, drops and noise at each receiver under simultaneous switching.",
                cap_candidates=sorted({p["ref"] for p in pads if re.fullmatch(r"C\d+", p["ref"])}),
            )
        if re.search(r"(?:^|[/_.-])(?:SW|LX|PHASE|BOOT|BST)\d*$", net, re.I) and net not in signals:
            flag(
                "possible_switch_node",
                net,
                "Identify the hot loop, commutation path, switch copper and capacitive victims.",
            )
        if (
            re.search(r"(?:^|[/_.-])(?:SENSE|ISENSE|SHUNT|KELVIN|FB)\w*$", net, re.I)
            and net not in signals
        ):
            flag(
                "possible_sense_path",
                net,
                "Verify Kelvin pickup and shared load current at the actual pad.",
            )
        if net.upper().endswith(("SHIELD", "CHASSIS")):
            flag(
                "shield_boundary",
                net,
                "Separate bare tabs, populated shell, chassis bond and ESD discharge path.",
            )
    return dict(
        basis="Terminal names and load counts only. Review candidates, not connectivity evidence.",
        physical_scope=frontiers(nets, intent),
        differential_candidates=pairs,
        strobe_candidates=strobes,
        findings=findings,
        release_authority=False,
    )


def coverage(p, results, routes, issues):
    """Account for missing cases even if every configured case converged."""
    lanes = {}
    for lane in p["lanes"]:
        bits = [*lane["dq"], lane["dm"]]
        missing = []
        by_case = {}
        for direction in ("write", "read"):
            for n in bits:
                if direction == "read" and n == lane["dm"]:
                    continue
                for edge in (-1, 1):
                    key = f"{direction}:{n}:{edge:+d}"
                    matches = []
                    for name, case in p.get("transients", {}).items():
                        result = results["transients"][name]
                        if (
                            result["status"] == "sensitivity"
                            and case["direction"] == direction
                            and case["ports"].get(n, {}).get("edge") == edge
                            and n in result["relative"]
                        ):
                            matches.append(name)
                    if not matches:
                        missing.append(key)
                    else:
                        by_case[key] = matches
        if missing:
            issues.append(
                dict(
                    type="bus_model_missing",
                    reason="switching_coverage",
                    net=lane["dqs"][0],
                    lane=lane["id"],
                    missing_count=len(missing),
                )
            )
        lanes[lane["id"]] = dict(covered=by_case, missing=missing)
    modeled = {
        u
        for name, case in p.get("transients", {}).items()
        if results["transients"][name]["status"] == "sensitivity"
        for bank in case["banks"]
        for u in bank["uids"]
    }
    routed = {s["uid"] for spans in routes.values() for s in spans if "a" in s}
    return dict(
        byte_edges=lanes,
        straight_or_arc_primitives=len(routed),
        primitives_with_a_modeled_interval=len(routed & modeled),
        residual_checks=[
            "Unselected parallel, curved and broadside intervals and aggressor patterns",
            "Dispersive material, weave, roughness, process and temperature corners",
            "Stitched return impedance, resonances, SSN and reference noise at each load",
            "Package, connector, installed raw card, nonlinear driver and receiver masks",
            "Training limits, turnaround, command, address, reset and ECC mapping",
        ],
        release_authority=False,
    )


def integrate(path, nets, data, report):
    config = data.get("bus_physics")
    survey = discover(nets, data, config)
    report["coverage_survey"] = survey
    if config is not None:
        from .bus_physics import analyze

        result = analyze(path, config, nets, data)
        report["bus_physics"] = result
        report["issues"].extend(result["issues"])
    elif survey["strobe_candidates"]:
        report["issues"].append(
            dict(
                type="bus_model_missing",
                net=survey["strobe_candidates"][0],
                candidates=survey["strobe_candidates"],
            )
        )
