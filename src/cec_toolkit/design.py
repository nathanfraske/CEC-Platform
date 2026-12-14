"""Project intent shared by intake, independent receiving, thermal screening and trials."""

from __future__ import annotations

from collections import defaultdict
import json
from pathlib import Path
import re
import shutil

from .design_native import SIGNAL, bind, inventory
from .intent_flow import compile_modes, fields, names, number, require
from .paths import captured_files, native_path, project_files, sha

FORMAT = "cec.pcb-intent.v1"
FILENAME = "pcb-intent.json"


def _read(path):
    def unique(pairs):
        data = dict(pairs)
        require(len(data) == len(pairs), "Duplicate field in " + str(path))
        return data

    return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique)


def _product(board, nets):
    path = board.parent / "pipeline-policy.json"
    if not path.is_file():
        return None
    spec = _read(path)
    require(spec.get("schema") == 1 and spec.get("board"), "Invalid captured product policy")
    params = spec["params"]
    from cec_current_binding import _name_matches

    selected, unresolved, unbound = [], [], []
    for name in params.get("critical_route_nets", []) + params.get("power_route_priority_nets", []):
        matches = _name_matches(name, nets)
        if len(matches) == 1:
            selected.append(matches[0])
        else:
            unresolved.append(name)
    limits = params.get("net_current_contracts", {})
    mapped = {}
    for key, cap in limits.items():
        number(cap, key)
        matches = _name_matches(key, nets)
        # Explicit CEC per-cable and per-port families. Never bind a bare
        # prefix such as +5V to unrelated rails or add ratings as loads.
        if not matches and key in ("/SENSEC", "/SENSEP", "/VCC_P"):
            pattern = re.escape(key) + (r"\d+" if key == "/VCC_P" else r"\d+_(HI|LO)")
            matches = [n for n in nets if re.search(pattern + "$", n)]
        elif not matches and key in ("/SENSE12V", "/SENSE3V3", "/SENSE5V", "/SENSE5VSB"):
            matches = [n for n in nets if n in (key + "_HI", key + "_LO")]
        elif len(matches) != 1:
            matches = []
        if not matches:
            unbound.append(key)
        for net in matches:
            require(net not in mapped, "Multiple product limits on " + net)
            mapped[net] = cap
    return dict(
        board=spec["board"],
        policy_sha256=sha(path),
        critical=sorted(set(selected)),
        unresolved=unresolved,
        conductor_ratings_A=limits,
        matched_ratings_A=mapped,
        unbound_ratings=unbound,
        basis=params.get("net_current_contract_notes", []),
    )


def _return_policy(data, signal, layers, nets, selectors):
    if not signal:
        require("returns" not in data, "Return rules require declared signal connections")
        return None
    require("returns" in data, "Declare reference foil and via budgets for signal connections")
    policy = data["returns"]
    fields(
        policy,
        "references anchors groups max_via_distance_mm max_reference_gap_mm launch_window_mm min_launch_mm "
        "min_contact_mm2 terminal_pad_reach_mm terminal_pad_min_area_mm2",
        "returns",
    )
    number(policy.get("max_reference_gap_mm"), "max_reference_gap_mm")
    from .return_paths import _profile

    mapping, *_ = _profile(policy, layers)
    for layer, refs in mapping.items():
        for _, net in refs:
            require(net in nets and net not in signal, f"Invalid reference net {net} on {layer}")
    from .design_returns import resolve_anchors

    refs = {net for rules in mapping.values() for _, net in rules}
    if "groups" in policy:
        groups = policy["groups"]
        require(
            "anchors" not in policy and isinstance(groups, dict) and groups,
            "Specify either common anchors or disjoint signal groups",
        )
        bound, covered = {}, set()
        for name, group in groups.items():
            fields(group, "connections anchors", name)
            members = names(group.get("connections"), name)
            require(all(m in data["connections"] for m in members), "Unknown return group member")
            targets = {data["connections"][m]["net"] for m in members}
            require(
                targets <= signal and not covered.intersection(targets),
                "Repeated or non-signal net in return groups",
            )
            covered.update(targets)
            bound[name] = dict(
                signals=sorted(targets),
                anchors=resolve_anchors(group.get("anchors"), refs, selectors),
            )
        require(covered == signal, "Return groups must cover every signal net")
        compiled = dict(policy, groups=bound)
    else:
        compiled = dict(policy, anchors=resolve_anchors(policy.get("anchors"), refs, selectors))
    return dict(
        compiled,
        net_pattern="^(?:" + "|".join(re.escape(n) for n in sorted(signal)) + ")$",
    )


def _plan(board, data, info, product):
    fields(
        data,
        "format design scope basis product stack components connections pairs signal_links route_limits returns "
        "circuits budgets source_limits_A series_ohm exclusive modes exclusions return_loops bus_physics",
        "design",
    )
    require(data.get("format") == FORMAT, "Expected a cec.pcb-intent.v1 profile")
    for key in ("design", "scope", "basis"):
        require(isinstance(data.get(key), str) and data[key].strip(), f"Missing design {key}")
    if "exclusions" in data:
        names(data["exclusions"], "exclusions")
    if product or "product" in data:
        require(
            product and data.get("product") == product["board"],
            "Mismatch with captured product policy",
        )
    layers, nets, native, selectors = info
    require(data.get("stack") == layers, f"Intent must match native copper order {layers}")
    components = defaultdict(list)
    for f in board.GetFootprints():
        components[f.GetReference()].append(f.GetValue())
    for ref, value in data.get("components", {}).items():
        require(components[ref] == [value], "Changed or ambiguous component " + ref)
    paths, pours, issues, measurements, pairs = bind(board, data, info)
    limits = data.get("route_limits", {})
    signal = {r["net"] for r in paths.values() if r["role"] in SIGNAL}
    require(
        isinstance(limits, dict)
        and signal <= limits.keys()
        and limits.keys() <= measurements.keys(),
        "Supply native route budgets for each signal and only declared connections",
    )
    for net, value in limits.items():
        require(isinstance(value, dict) and value, f"Missing budgets on {net}")
        if net in signal:
            require(
                {"allowed_layers", "max_vias", "max_total_length_mm"} <= value.keys(),
                f"Supply layer, via count and total length budgets on {net}",
            )
        if "allowed_layers" in value:
            require(
                set(names(value["allowed_layers"], net)) <= set(layers), f"Unknown layer for {net}"
            )
        if "max_vias" in value:
            require(type(value["max_vias"]) is int, f"Integer via budget required on {net}")
        if "max_width_mm" in value:
            require(
                value["max_width_mm"] >= value.get("min_width_mm", 0), f"Reversed widths on {net}"
            )
    references = _return_policy(data, signal, layers, nets, selectors)
    if references:
        for net in signal:
            require(
                set(limits[net]["allowed_layers"]) <= references["references"].keys(),
                f"Reference foil missing for an allowed layer of {net}",
            )
    modes, allocation = compile_modes(data, paths)
    for mode in modes:
        for ref in mode["scenario"]["component_power"]:
            require(len(components[ref]) == 1, "Component heat target missing or ambiguous " + ref)
    if product:
        for net, limit in product["matched_ratings_A"].items():
            if net in data.get("budgets", {}):
                require(
                    data["budgets"][net]["max_A"] <= limit,
                    f"Budget exceeds product ceiling on {net}",
                )
    return paths, pours, issues, measurements, pairs, references, modes, allocation


def compile_design(board_path, out, *, include_inventory=False):
    import pcbnew as k
    import cec_swig_guard
    from .review import _save, _route_limits

    cec_swig_guard.pin()
    board_path = Path(board_path)
    profile = board_path.parent / FILENAME
    if (
        not profile.is_file()
        and not include_inventory
        and not (board_path.parent / "pipeline-policy.json").is_file()
    ):
        return None
    identity = sha(board_path)
    board = k.LoadBoard(str(board_path))
    info = inventory(board)
    layers, nets = info[:2]
    product = _product(board_path, nets)
    report = dict(
        board_sha256=identity,
        product=product,
        stack=layers,
        connections={},
        issues=[],
        pours=[],
        thermal_modes=[],
        route_limits={},
        coverage="undeclared",
        policy_sha256=sha(profile) if profile.is_file() else None,
        release_authority=False,
    )
    if profile.is_file():
        data = _read(profile)
        paths, pours, issues, measurements, pairs, returns, modes, allocation = _plan(
            board, data, info, product
        )
        report.update(
            design=data["design"],
            scope=data["scope"],
            basis=data["basis"],
            exclusions=data.get("exclusions", []),
            coverage="declared_scope",
            connections=paths,
            pours=pours,
            issues=issues,
            measurements=measurements,
            pairs=pairs,
            returns=returns,
            thermal_modes=modes,
            allocations=allocation,
            route_limits=data.get("route_limits", {}),
            declaration=data,
        )
        if "return_loops" in data:
            from .return_loops import check

            report["return_loops"] = check(board, k, info, paths, data, issues)
        # Include measurements for the standalone preflight. Receiving uses
        # the same limit checker with the combined profile on the saved board.
        report["route_findings"] = list(_route_limits(board, report))
    from .bus_survey import integrate

    integrate(board_path, nets, report.get("declaration", {}), report)
    by_net = defaultdict(list)
    for row in report["connections"].values():
        by_net[row["net"]].append(row)
    if product:
        for selector in product["unresolved"]:
            report["issues"].append(dict(type="product_selector_unresolved", id=selector))
        for net in product["critical"]:
            if net not in by_net:
                report["issues"].append(dict(net=net, type="product_path_undeclared"))
        if product["conductor_ratings_A"] and not report["thermal_modes"]:
            report["issues"].append(dict(type="product_modes_undeclared"))
    report["unassigned_nets"] = sorted(nets.keys() - by_net.keys())
    report["routing_plan"] = sorted(
        [
            dict(
                net=net,
                priority=min([row["priority"] for row in group] or [1]),
                roles=sorted({r["role"] for r in group}),
                connections=sorted(r["id"] for r in group),
                route_limits=report["route_limits"].get(net),
                allow_trim=bool(group) and all(r.get("allow_trim") for r in group),
                ceiling_A=(product or {}).get("matched_ratings_A", {}).get(net),
                protect=not group or any(r.get("protect", False) for r in group),
            )
            for net in sorted(
                set(by_net)
                | set((product or {}).get("critical", []))
                | set((product or {}).get("matched_ratings_A", {}))
            )
            for group in [by_net[net]]
        ],
        key=lambda r: (r["priority"], r["net"]),
    )
    if include_inventory:
        path = out / "terminal-inventory.json"
        _save(
            path,
            dict(
                board_sha256=identity,
                nets=nets,
                product=product,
                stack=layers,
                unassigned=report["unassigned_nets"],
                release_authority=False,
            ),
        )
        report["inventory"] = str(path)
    require(sha(board_path) == identity, "Board changed during intent checks")
    _save(out / "design-intent.json", report)
    return report


def summary(report, out):
    if report is None:
        return dict(coverage="undeclared", release_authority=False)
    return dict(
        coverage=report["coverage"],
        board_sha256=report["board_sha256"],
        profile_sha256=report["policy_sha256"],
        product=(report["product"] or {}).get("board"),
        product_policy_sha256=(report["product"] or {}).get("policy_sha256"),
        design=report.get("design"),
        scope=report.get("scope"),
        connections=len(report["connections"]),
        return_loops={key: row["status"] for key, row in report.get("return_loops", {}).items()},
        bus_physics=report.get("bus_physics", {}).get("summary"),
        survey_findings=len(report.get("coverage_survey", {}).get("findings", [])),
        unassigned_nets=len(report["unassigned_nets"]),
        issues=len(report["issues"]) + len(report.get("route_findings", [])),
        modes=[m["id"] for m in report["thermal_modes"]],
        report=str(out / "design-intent.json"),
        release_authority=False,
    )


def private_project(workspace, source, out, override=None):
    from .receiving import examine

    identity = sha(source)
    project = out / "project"
    files = captured_files(source, project_files(source)[0], override)
    for name, path in files.items():
        dest = project / name
        dest.parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(path, dest)
        require(sha(path) == sha(dest), "Changed project dependency " + name)
    native = examine(project / source.name, out, refill=True, parity=True, erc=True)
    require(identity == native["input_board_sha256"] == sha(source), "Source changed during intake")
    return native


def inspect(workspace, args, out):
    from .review import _save

    source = native_path(args["board"], workspace)
    override = native_path(args["design_profile"], workspace) if "design_profile" in args else None
    native = private_project(workspace, source, out, override)
    report = compile_design(native["board"], out, include_inventory=True)
    if report["coverage"] == "undeclared":
        draft = out / "pcb-intent.draft.json"
        _save(
            draft,
            dict(
                format=FORMAT,
                design=source.stem,
                scope="",
                basis="",
                stack=report["stack"],
                **({"product": report["product"]["board"]} if report["product"] else {}),
                connections={},
            ),
        )
        native["draft"] = str(draft)
    return dict(
        native,
        design_intent=summary(report, out),
        inventory=report["inventory"],
        stage="binding_only",
        review_required=True,
        next_step="Use bulk_receive for filled-pour, reference and thermal checks.",
    )


def enroll(report, policy, profile):
    """A sidecar can add checks but cannot override declared design intent."""
    if not report:
        return profile
    explicit = report.get("declaration", {})
    if explicit:
        limits = policy.setdefault("route_limits", {})
        for net, budget in report["route_limits"].items():
            require(
                net not in limits or budget == limits[net], "Conflicting route limits on " + net
            )
            limits[net] = budget
        for key in ("returns", "thermal_modes"):
            value = report.get(key)
            if value:
                require(
                    key not in policy or policy[key] == value, "Conflicting design profile " + key
                )
                policy[key] = value
        critical = {row["net"] for row in report["connections"].values() if row["role"] in SIGNAL}
        if critical:
            policy["critical_nets"] = sorted(set(policy.get("critical_nets", [])) | critical)
        if report["pours"]:
            profile = (
                profile if profile is not None else dict(format="cec.pour-fill.v1", connections=[])
            )
            profile["connections"].extend(report["pours"])
    return profile


def authorized_changes(before, after, plan):
    """Routing trials may only change declared, unprotected nets. Preserve rule areas."""
    import pcbnew as k
    from cec_thermal_overlay import _polyset_signature
    from .observations import _changed_route_nets

    def zones(board):
        return {
            z.m_Uuid.AsString(): (
                z.GetNetname(),
                z.GetIsRuleArea(),
                z.GetLayerSet().FmtHex(),
                _polyset_signature(z.Outline()),
                z.GetAssignedPriority(),
                z.GetMinThickness(),
                z.GetLocalClearance(),
                int(z.GetPadConnection()),
                z.GetThermalReliefGap(),
                z.GetThermalReliefSpokeWidth(),
                z.GetDoNotAllowTracks(),
                z.GetDoNotAllowVias(),
                z.GetDoNotAllowPads(),
                z.GetDoNotAllowFootprints(),
                z.GetDoNotAllowZoneFills(),
            )
            for z in board.Zones()
        }

    a, b = k.LoadBoard(str(before)), k.LoadBoard(str(after))
    changed = _changed_route_nets(a, b, k)
    x, y = zones(a), zones(b)
    rules = False
    for uid in x.keys() | y.keys():
        if x.get(uid) != y.get(uid):
            for row in (x.get(uid), y.get(uid)):
                if row:
                    changed.add(row[0])
                    rules = rules or row[1]
    editable = {item["net"] for item in plan if item["roles"] and not item["protect"]}
    return dict(
        changed=sorted(changed),
        outside_edit_scope=sorted(changed - editable),
        rule_area_changed=rules,
    )
