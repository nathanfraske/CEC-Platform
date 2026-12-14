"""Evaluate byte flight, copper and declared electrical sensitivities on one saved board."""

import argparse
from collections import Counter
import json
from pathlib import Path

from .bus_budget import budget, sensitivities, validate
from .bus_geometry import assess, spans, unmatched, full_walk
from .bus_survey import discover, coverage
from .paths import sha


def measure(path, p, issues):
    from cec_bus_routing import NativeFlight

    cfg = dict(
        layer_sections={r["layer"]: r["layer"] for r in p["sections"]},
        channels={
            net: dict(target_ohm=leg["target_ohm"], legs=[dict(net=net)])
            for net, leg in p["legs"].items()
        },
    )
    for key in ("layer_depth_mm", "barrel_ps_per_mm"):
        if key in p:
            cfg[key] = p[key]
    sections = dict(
        rows=[
            dict(section=r["layer"], target_ohm=r["ohm"], ps_per_mm=r["ps_per_mm"])
            for r in p["sections"]
        ]
    )
    native = NativeFlight(path, cfg, sections)
    if native.layers != [
        native.board.GetLayerName(lid) for lid in native.board.GetEnabledLayers().CuStack()
    ]:
        raise ValueError("Nonphysical foil order")
    measured, routes = {}, {}
    inventory = {net: set() for net in p["legs"]}
    for uid, item in native.tracks.items():
        inventory[item.GetNetname()].add(uid)
    for net, leg in p["legs"].items():
        try:
            row, ids = native.trace(dict(net=net, source_ps=leg["package_ps"], **leg))
        except ValueError as exc:
            row, ids = dict(net=net, status="unmeasured", reason=str(exc)), []
        measured[net] = row
        pads = sorted(
            f"{ref}.{pad}"
            for (ref, pad), group in native.pads.items()
            for item in group
            if item.GetNetname() == net
        )
        if any(
            item.GetParentFootprint().IsDNP()
            for group in native.pads.values()
            for item in group
            if item.GetNetname() == net
        ):
            row["status"] = "unpopulated_endpoint"
        if pads != sorted([leg["source"], leg["sink"]]):
            issues.append(
                dict(
                    type="bus_topology_hold",
                    reason="unmodeled_loads",
                    net=net,
                    terminals=pads,
                    severity="blocking",
                )
            )
            row["status"] = "unmodeled_loads"
        extra = sorted(inventory[net] - set(ids))
        if row["status"] == "ok" and extra:
            covered, outside = unmatched(native, net, ids, extra)
            row["contained_access_strokes"] = covered
            if outside:
                try:
                    route, ordered = full_walk(native, net, leg, inventory[net])
                except ValueError as exc:
                    row.update(
                        status="unverified_extra_metal", untraversed_uuids=outside, reason=str(exc)
                    )
                else:
                    # Retain the shortest-access result. An independent simple
                    # chain supports a second convention, not a correction to add.
                    total = sum(s["ps"] for s in route)
                    delta = total - row["board_ps"]
                    row["access_sensitivity"] = dict(
                        full_centerline_ps=total,
                        delta_ps=delta,
                        ordered_uuids=ordered,
                        exposed_uuids=outside,
                    )
                    row["arrival_ps"][0] += min(0, delta)
                    row["arrival_ps"][2] += max(0, delta)
                    issues.append(
                        dict(type="bus_access_review", net=net, track_uuids=outside, delta_ps=delta)
                    )
                    routes[net] = route
                    continue
        if row["status"] != "ok":
            row.pop("arrival_ps", None)
        try:
            routes[net] = spans(native, net, leg, ids, row)
        except ValueError as exc:
            row["geometry_hold"] = str(exc)
            issues.append(
                dict(
                    type="bus_topology_hold",
                    reason=row.get("reason", str(exc)),
                    net=net,
                    status=row["status"],
                    track_uuids=row.get("untraversed_uuids", []),
                    severity="blocking",
                )
            )
    return native, measured, routes


def analyze(path, p, nets=None, intent=None):
    from .design_native import inventory

    validate(p)
    tag = sha(path)
    if p.get("board_sha256", tag) != tag:
        raise ValueError("Bus profile board digest mismatch")
    issues = []
    native, measured, routes = measure(path, p, issues)
    if nets is None:
        nets = inventory(native.board)[1]
    discovery = discover(nets, intent, p)
    for row in discovery["findings"]:
        if row["kind"] == "outside_byte_model":
            issues.append(dict(type="bus_model_missing", net=row["net"]))
    timing = budget(p, measured, issues)
    layout = assess(native, p, routes, issues)
    results = {}
    for family in ("transients", "patches"):
        runs = results[family] = {}
        if not p.get(family):
            issues.append(dict(type="bus_model_missing", reason=family))
        for name, case in p.get(family, {}).items():
            try:
                if family == "transients":
                    from .bus_transient import sweep

                    row = sweep(p, routes, case)
                else:
                    from .bus_patch import study

                    row = study(native, case)
            except (ValueError, ArithmeticError, RuntimeError) as exc:
                row = dict(status="unmeasured", reason=str(exc))
            runs[name] = row
            if row["status"] != "sensitivity":
                issues.append(
                    dict(
                        type="bus_model_hold",
                        model=family,
                        case=name,
                        reason=row.get("reason", row["status"]),
                    )
                )
    if sha(path) != tag or native.tag != tag:
        raise ValueError("Board changed during analysis")
    results["coverage"] = coverage(p, results, routes, issues)
    sensitivities(p, timing, results, issues)
    summary = dict(
        legs=len(measured),
        ordered_routes=len(routes),
        devices=len(timing["devices"]),
        issues=dict(Counter(r["type"] for r in issues)),
        release_authority=False,
    )
    return dict(
        format="cec.bus-physics-report.v1",
        board_sha256=tag,
        basis=p["basis"],
        summary=summary,
        measured=measured,
        timing=timing,
        layout=layout,
        discovery=discovery,
        issues=issues,
        **results,
        release_authority=False,
    )


def main():
    from .design import _read

    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("board", "profile", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    policy = sha(args.profile)
    profile = _read(args.profile)
    output = analyze(
        args.board,
        profile.get("bus_physics", profile),
        intent=profile if "bus_physics" in profile else None,
    )
    if sha(args.profile) != policy:
        raise ValueError("Bus inputs changed")
    output["profile_sha256"] = policy
    payload = json.dumps(output, allow_nan=False, indent=2)
    with args.output.open("x", encoding="utf8") as f:
        f.write(payload + "\n")
    print(output["summary"])


if __name__ == "__main__":
    main()
