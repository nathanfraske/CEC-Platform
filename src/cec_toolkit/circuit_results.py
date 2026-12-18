"""Translate independent sheet potentials into voltage lost in each closed loop."""

import math


def _key(bank):
    return tuple(sorted(pad["uuid"] for pad in bank))


def _measure(design, mode, run):
    """Each subtraction stays on one net. The absolute DC supply is unknown."""
    allocation = design["allocations"][mode]
    contacts = {}
    for net, sides in run["bank_potentials"].items():
        for side, banks in sides.items():
            for bank in banks:
                key = (net, side, tuple(bank["pad_uuids"]))
                if key in contacts or not key[2]:
                    raise ValueError(f"Ambiguous terminal potential on {net}")
                contacts[key] = bank

    usage = dict.fromkeys(contacts, 0.0)
    paths = design["connections"]
    results = {}
    for name, amps in allocation["circuits_A"].items():
        if amps == 0:
            continue
        circuit = design["declaration"]["circuits"][name]
        drops = {}
        for leg in circuit["out"] + circuit["back"]:
            row = paths[leg]
            source = (row["net"], "src", _key(row["source"]))
            sink = (row["net"], "sink", _key(row["sink"]))
            if source not in contacts or sink not in contacts:
                raise ValueError(f"No solved terminal potential for {mode}/{leg}")
            usage[source] += amps
            usage[sink] += amps
            drops[leg] = contacts[source]["mean_mV"] - contacts[sink]["mean_mV"]
        series = {ref: allocation["series_mV"][ref] for ref in allocation["series_devices"][name]}
        results[name] = dict(
            current_A=amps,
            legs_mV=drops,
            out_mV=math.fsum(drops[k] for k in circuit["out"]),
            return_mV=math.fsum(drops[k] for k in circuit["back"]),
            series_mV=series,
            drop_mV=math.fsum([*drops.values(), *series.values()]),
        )
    # The same return bank may service several loads. A shared resistor
    # contributes I_total * R to each using branch and I_total² * R once.
    for key, bank in contacts.items():
        if not math.isclose(usage[key], bank["amps"], rel_tol=1e-9, abs_tol=1e-12):
            raise ValueError(f"Electrode current disagrees with loop allocation on {key[0]}")
    expected = math.fsum([*run["copper_W"].values(), *allocation["series_W"].values()])
    delivered = math.fsum(r["current_A"] * r["drop_mV"] / 1000 for r in results.values())
    if not math.isclose(delivered, expected, rel_tol=1e-6, abs_tol=1e-10):
        raise ValueError(f"Loop power does not reconcile with copper and series loss in {mode}")
    run["loop_power"] = dict(
        terminal_W=delivered, copper_and_series_W=expected, residual_W=delivered - expected
    )
    run["circuits"] = results


def evaluate(design, mode, mesh, issues, unavailable, *, required_grids=3):
    """Screen every active circuit on every usable pitch. Never fill a missing result with zero."""
    if not design or mode not in design.get("allocations", {}):
        return {}
    active = design["allocations"][mode]["circuits_A"]
    observations = {name: [] for name, amps in active.items() if amps > 0}
    for run in mesh["runs"]:
        if not run["usable"]:
            continue
        _measure(design, mode, run)
        for name, circuit in run["circuits"].items():
            observations[name].append(circuit["drop_mV"])

    summary = {}
    for name, values in observations.items():
        limit = design["declaration"]["circuits"][name].get("max_loop_drop_mV")
        peak = max(values, default=None)
        if limit is not None:
            if len(values) != max(3, required_grids):
                unavailable.append("max_loop_drop_mV:" + name)
            if peak is not None and peak > limit:
                issues.append("max_loop_drop_mV:" + name)
        if any(value < -1e-6 for value in values):
            mesh["errors"].append("negative_loop_drop:" + name)
        if any(
            not math.isclose(a, b, rel_tol=mesh["tolerances"]["relative_loss"], abs_tol=1e-6)
            for a, b in zip(values, values[1:])
        ):
            mesh["errors"].append("loop_drop_changed:" + name)
        summary[name] = dict(
            current_A=active[name],
            max_loop_drop_mV=limit,
            worst_drop_mV=peak,
            usable_grids=len(values),
        )
    return summary
