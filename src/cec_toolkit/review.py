"""Repeatable engineering review on the exact board saved by native receive."""

from collections import Counter, defaultdict
import hashlib
import json
import math
from pathlib import Path

from .paths import native_path, sha
from .repair_plan import group_actions, native_issues, native_measurement, order, write_table


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _save(path, data):
    path.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def profile_for(workspace, args, board):
    def read(key, filename):
        p = native_path(args[key], workspace) if key in args else board.parent / filename
        if key in args or p.is_file():
            return json.loads(p.read_text(encoding="utf-8-sig"))
        return None

    data = read("review_profile", "pcb-review-profile.json")
    if data is None:
        data = {"format": "cec.pcb-review.v1"}
    keys = {
        "format",
        "critical_nets",
        "allow_curved_nets",
        "required_pour_connections",
        "returns",
        "route_limits",
        "low_speed",
        "bend_threshold_deg",
        "drill_reserve_mm",
        "mask_web_review_mm",
        "pad_plating_review_mm",
        "thermal_modes",
    }
    if not isinstance(data, dict) or data.get("format") != "cec.pcb-review.v1" or set(data) - keys:
        raise ValueError("Expected a cec.pcb-review.v1 profile with known fields")
    for key in ("critical_nets", "allow_curved_nets", "required_pour_connections"):
        values = data.get(key, [])
        if (
            not isinstance(values, list)
            or not all(isinstance(n, str) and n for n in values)
            or len(set(values)) != len(values)
            or key in data
            and not values
        ):
            raise ValueError(f"{key} must name unique nonempty targets")
    if "return_profile" in args or "returns" not in data:
        value = read("return_profile", "return-profile.json")
        if value is not None:
            data["returns"] = value
    if "returns" in data and not isinstance(data["returns"], dict):
        raise ValueError("Return assessment requires a reference map")
    if not isinstance(data.get("route_limits", {}), dict):
        raise ValueError("route_limits must map exact net names to budgets")
    return data


def _route_limits(board, profile):
    import pcbnew as k

    groups = defaultdict(list)
    for track in board.GetTracks():
        groups[track.GetNetname()].append(track)
    limits = profile.get("route_limits", {})
    targets = (
        set(limits)
        | set(profile.get("critical_nets", []))
        | set(profile.get("allow_curved_nets", []))
    )
    from .signal_graph import via_only_routes

    candidates = {
        net: groups[net][0]
        for net in targets
        if len(groups[net]) == 1 and isinstance(groups[net][0], k.PCB_VIA)
    }
    verified = via_only_routes(board, k, candidates)
    for net in sorted(targets):
        tracks = [t for t in groups[net] if not isinstance(t, k.PCB_VIA)]
        if not tracks and net not in verified:
            yield dict(net=net, type="required_route_missing")
        config = limits.get(net, {})
        names = {
            "min_width_mm",
            "max_width_mm",
            "max_total_length_mm",
            "max_vias",
            "allowed_layers",
        }
        if not isinstance(config, dict) or set(config) - names or net in limits and not config:
            raise ValueError(f"Invalid route budget for {net}")
        for key, budget in config.items():
            if key == "allowed_layers":
                if (
                    not isinstance(budget, list)
                    or not budget
                    or not all(isinstance(x, str) for x in budget)
                ):
                    raise ValueError("allowed_layers requires foil names")
                if net in verified:
                    for layer in sorted(set(verified[net]["layers"]) - set(budget)):
                        yield dict(
                            net=net,
                            layer=layer,
                            type=key,
                            budget=budget,
                            via_uuid=verified[net]["via_uuid"],
                        )
            elif type(budget) not in (float, int) or not math.isfinite(budget) or budget < 0:
                raise ValueError(f"Invalid budget for {net} {key}")
            if key in ("max_total_length_mm", "max_vias"):
                value = (
                    sum(t.GetLength() / 1e6 for t in tracks)
                    if key == "max_total_length_mm"
                    else len(groups[net]) - len(tracks)
                )
                if value > budget + 1e-9:
                    yield dict(net=net, type=key, value=value, budget=budget)
                continue
            for t in tracks:
                width = t.GetWidth() / 1e6
                layer = t.GetLayerName()
                if (
                    key == "allowed_layers"
                    and layer not in budget
                    or key == "min_width_mm"
                    and width < budget
                    or key == "max_width_mm"
                    and width > budget
                ):
                    yield dict(
                        net=net,
                        layer=layer,
                        type=key,
                        width_mm=width,
                        budget=budget,
                        track_uuid=t.m_Uuid.AsString(),
                        at_mm=[t.GetStart().x / 1e6, t.GetStart().y / 1e6],
                    )


ACTIONS = {
    "loop_via_recontact": "Check the separate contact on the via ring for bypassed tuning or a deliberate second feed. Recompute electrical length before editing.",
    "open_pour_notch": "Review this open edge against the supply or return path. Preserve functional cutouts, clearance and thermal reliefs.",
    "open_power_shoulder": "Review the local feed and lands with copper_refine. Check adjacent nets and current before widening the pour.",
    "one_via_pour_lobe": "Check the plated barrel on all layers. Trim the separated lobe only if it serves no other contact or return function.",
    "local_copper_unverified": "Refill and inspect the native ring before inferring any safe copper changes.",
    "bus_timing_hold": "Bind per-device flights and pair limits. Recheck every data bit and mask against its strobe.",
    "bus_model_missing": "Supply the missing byte, switching or field study and its input basis.",
    "bus_model_hold": "Inspect model scope, convergence and receiver crossings before using a timing change.",
    "bus_access_review": "Compare the complete unbranched centerline with the shorter pad access. Resolve exposed metal before timing credit.",
    "bus_topology_hold": "Resolve loaded branches, ambiguous copper and endpoint access before timing this leg.",
    "bus_unmodeled_gap": "Compare the exposed gap outside this byte with film and include the affected pair in SI review.",
    "bus_etch_closure": "Verify the exposed gap against CAM and supplier tolerances. Open nonlocal folds.",
    "bus_reference_hold": "Locate the interrupted reference or nearby void edge and check the closed return.",
    "bus_launch_review": "Check flashed transfer vias, antipads and unused barrel on the actual reference layers.",
    "bus_mixed_foils": "Review foil changes outside breakout and compare the complete byte across stack corners.",
    "covered_backtrack": "Trace each arm and any pour contact before changing the doubled run. Preserve width and all terminals.",
    "offset_covered_contact": "Inspect the offset strokes for a branch or parallel feed before adjusting the overlap.",
    "offset_acute_contact": "Verify cap contact and adjacent fill. Preserve the connection when centering the joint.",
    "trace_overshoot_stub": "Inspect downstream metal and locks before trying a trim.",
    "reverse_diagonal_jog": "Trial a shorter route and check current, timing and branch access.",
    "return_loop_unmeasured": "Verify both launch models, return pads, saved copper and flashed barrel transitions.",
    "max_loop_nH": "Check return detours, layer changes and both launch assumptions before rerouting.",
    "copper_shortcut": "Inspect the overlapping traces on this foil. Separate unintended paths and repeat timing.",
    "copper_shortcut_unverified": "Resolve the uncertain contact before using the centerline delay.",
    "planar_loop": "Trace both paths. Check delay ambiguity and record any intended parallel feed.",
    "cross_layer_loop": "Verify intended stitching, current sharing and Kelvin isolation.",
    "interlayer_series_foldback": "Preserve the terminal path. Review a shorter foil transition against clearance, current and timing. Never auto-delete this via.",
    "interlayer_foldback_unverified": "Inspect the saved fills and connectivity evidence. Repeat the cut check on this net before disposition.",
    "acute_departure": "Inspect the escape direction, land geometry and neighboring copper.",
    "abrupt_bend": "Check tangency and spacing before trying a shorter alternative.",
    "return": "Follow the signal over saved reference copper and verify the local return transfer.",
    "pour": "Inspect the filled throat, relief spokes and terminal contact on the named foil.",
    "pour_throat": "Check the measured local cut against the required current path. Preserve reliefs and validate on a finer field.",
    "pour_lane_interruption": "Inspect the two local arms and nearby antipads. Check where the current can actually detour.",
    "sheet_current_concentration": "Review signed flow and face density here on another grid. Check actual copper and temperature before rerouting.",
    "low_branch_utilization": "Trace the quiet arm to both ends and check its via access and parallel function before changing copper.",
    "route": "Check the specified conductor budget and the full path through its branches.",
    "fabrication": "Inspect the drill pair, local copper and chosen supplier floor before moving the hole.",
    "cross_part_mask_opening": "Inspect the shared opening on the plotted mask. Confirm solder isolation and assembly intent even for one net.",
    "narrow_mask_web": "Compare the plotted web to mask registration and minimum web capability for the specified process.",
    "mask_openings_touch": "Verify whether these touching apertures merge in the mask film and whether a shared opening is intended.",
    "silk_over_other_mask": "Check the clipped legend against this exposed land and preserve orientation markings.",
    "cross_part_paste_overlap": "Inspect both components on the stencil, including filled regions and pad flashes. Confirm separate deposits.",
    "cross_part_silk_overlap": "Inspect both component markings on the final legend film for readability.",
    "dnp_paste": "Verify the assembly variant and inspect the final stencil for paste at this unpopulated site.",
    "via_bore_crosses_land": "Review the drilled edge against the solder land, mask and stencil. Verify capture and requested via finish.",
    "via_in_pad": "Confirm net ownership, bore enclosure, fill and cap on the final manufacturing package.",
    "pad_plating": "Inspect nominal copper, bore and actual aperture gaps. Check any shared plane before changing the land.",
    "pad_plating_incomplete": "Resolve the unmeasured pad, drill or aperture before relying on this screen.",
    "assembly_layers_incomplete": "Resolve the unmeasured geometry and compare mask, stencil and legend plots.",
    "thermal": "Review the named load, endpoint proof, heat ledger and grid comparison.",
    "contour": "Check the wide-track outline, landing and solder clearance.",
    "intent": "Check the named connection against its terminals, role and authorized operating scope.",
    "kelvin_bypass": "Separate sense from force copper outside the shunt pickup and repeat the copper cut.",
    "kelvin_layer_path": "Restore a direct sense trace on the specified pickup foil.",
    "product_modes_undeclared": "Specify the actual simultaneous circuits and return allocations before thermal review.",
    "reference_anchor_open": "Connect the named equipment grounds before crediting their shared return.",
    "reference_island_without_anchor": "Trace the projected island to a connected land or move the signal over anchored return copper.",
    "pair_path_unmeasured": "Verify bare copper on every leg, populated links and unique terminal access.",
    "max_path_delta_mm": "Compare the active trace and barrel lengths for this orientation.",
    "max_path_mm": "Trace the named lane through its ordered stages and inspect detours.",
    "max_via_delta": "Review the vias actually traversed by each selected lane.",
    "max_branch_trace_mm": "Inspect inactive branches and taps separately from the active route.",
    "pair_geometry": "Check both lanes together, including escapes, vias and the actual timing budget.",
    "separate_pad_groups": "Trace the disconnected pads through the refilled copper. Verify all groups after rerouting.",
    "drc_error": "Inspect the exact native objects and resolve the reported rule violation.",
    "library_table_skipped": "Check table type and syntax, including spacing between fields. Rerun DRC and ERC before triaging missing parts.",
    "library_table_unreadable": "Check the table path, permissions and syntax. Rerun DRC and ERC before triaging individual library entries.",
    "native": "Resolve the recorded native finding and repeat refill, DRC and connectivity.",
}


def review(workspace, result, out, profile, pour_profile, craft, fills, *, design=None):
    import pcbnew as k
    from .observations import bends
    from .return_paths import audit_return_paths

    board = Path(result["board"])
    identity = result["checked_board_sha256"]
    whole = out / "whole-board"
    whole.mkdir()
    bend_args = {"board": str(board), "threshold_deg": profile.get("bend_threshold_deg", 5.0)}
    result["whole_board_bends"] = bends(workspace, bend_args, whole)
    detail = json.loads((whole / "bends.json").read_text())
    reports = [detail, craft, fills]
    routing = {r["net"]: r for r in (design or {}).get("routing_plan", [])}
    rows = []
    scope = {
        "design": "assessed" if design and design.get("declaration") else "unassessed",
        "pours": "unassessed",
        "returns": "unassessed",
        "route_limits": "unassessed",
        "low_speed": "unassessed",
    }

    def add(group, item, rule=None):
        rule = rule or item.get("type", group)
        xy = item.get("at_mm") or item.get("position_mm")
        if xy is None and item.get("at_nm"):
            xy = [v / 1e6 for v in item["at_nm"]]
        if xy is None and item.get("foil_components"):
            xy = item["foil_components"][0].get("at_mm")
        ids = set()
        for key in (
            "track_uuids",
            "zone_uuids",
            "native_uuids",
            "barrel_uuids",
            "closest_pair",
            "uuids",
        ):
            ids.update(item.get(key) or [])
        for key in ("uuid", "track_uuid", "via_uuid"):
            if item.get(key):
                ids.add(item[key])
        net = item.get("net") or ""
        layer = item.get("layer") or "/".join(item.get("layers") or item.get("signal_layers") or [])
        witness = [
            group,
            rule,
            net,
            layer,
            xy,
            sorted(ids),
            item.get("id"),
            item.get("terminal_mm"),
            item.get("basis"),
            item.get("margin_mm"),
            item.get("total_gap_mm"),
            item.get("reference"),
            item.get("value"),
            item.get("width_mm"),
        ]
        if group == "native" and rule != "native_findings":
            witness.append(native_measurement(item))
        urgent = (
            group in ("native", "thermal", "return", "route", "intent")
            or item.get("severity") == "blocking"
        )
        priority = 1 if urgent or group == "pour" and rule != "empty_or_fragmented_field" else 2
        decision = routing.get(net, {})
        priority = min(priority, decision.get("priority", 2))
        location = item["id"] if item.get("table") and group == "native" else xy or sorted(ids) or rule
        site = _digest([net, layer, location])[:16]
        rows.append(
            dict(
                id=_digest(witness)[:24],
                priority=priority,
                site=site,
                group=group,
                rule=rule,
                net=net,
                layer=layer,
                xy_mm=xy,
                native_ids=sorted(ids),
                roles=decision.get("roles", []),
                connections=decision.get("connections", []),
                protected=decision.get(
                    "protect", bool(design and (design.get("product") or design.get("declaration")))
                ),
                evidence=item,
                action=ACTIONS.get(
                    rule,
                    ACTIONS["pad_plating"]
                    if "drill" in item and "bore" in item
                    else ACTIONS.get(group, "Inspect the saved copper and adjacent routes."),
                ),
            )
        )

    if design:
        reports.append(design)
        for issue in design["issues"]:
            add("intent", issue)
    table_issues = result.get("library_tables", {}).get("findings", [])
    for issue in table_issues:
        add("native", issue)
    if result["state"] != "native_checks_passed":
        for issue in native_issues(out):
            add("native", issue)
        if (
            not table_issues
            or result["drc"].get("error")
            or result["unconnected_items"]
            or result.get("missing_pad_connections")
            or result.get("schematic_parity")
            or (result.get("erc_severity") or {}).get("error")
        ):
            add(
                "native", dict(drc=result["drc"], opens=result["unconnected_items"]), "native_findings"
            )
    loops = craft.get("trace_loops") or {}
    from .local_copper import audit as local_audit
    local = local_audit(board, loops=loops)
    reports.append(local)
    _save(out / "local-copper.json", local)
    scope["local_copper"] = "assessed" if local["complete"] else "incomplete"
    result["local_copper"] = dict(summary=local["summary"], complete=local["complete"],
                                  report=str(out / "local-copper.json"))
    for observation in local["observations"]:
        add("craft", observation)
    for loop in local["loops"]:
        for tap in loop["via_recontacts"]:
            add("craft",dict(tap,layer=loop["layer"],net=loop["net"]),"loop_via_recontact")
    for failure in local["unresolved"]:
        add("craft", dict(failure, uuid=failure.get("zone"), severity="blocking"),
            "local_copper_unverified")
    if (
        not craft.get("complete")
        or not loops.get("complete")
        or not craft.get("power_contours", {}).get("complete")
    ):
        add("craft", {}, "craft_incomplete")
    # Keep headings and manufacturing inventory separate from the local
    # repair list. Preserve each individual witness in the trial comparison.
    inventory = []

    def reserve(group, item, code):
        inventory.append(dict(group=group, id=_digest([group, code, item])[:24]))

    for item in craft.get("issues", []):
        add("craft", item)
    for item in craft.get("non_octilinear", []):
        reserve("heading", item, item["type"])
    result["heading_inventory"] = dict(Counter(q["type"] for q in craft.get("non_octilinear", [])))
    from cec_drill_margin import audit as drill_audit
    from . import assembly_layers, pad_plating

    drill = drill_audit(board, reserve_mm=profile.get("drill_reserve_mm", 0.05))
    reports.append(drill)
    _save(out / "drill-margin.json", drill)
    result["drill_margin"] = dict(summary=drill["summary"], report=str(out / "drill-margin.json"))
    if not drill["complete"]:
        add("fabrication", {}, "drill_inventory_incomplete")
    for item in drill["findings"]:
        if item["status"] == "below_floor":
            add(
                "fabrication",
                item
                | dict(
                    net=item["source"].get("net"),
                    at_mm=item["source"].get("at_mm"),
                    native_uuids=[item["source"]["uuid"], item["target"]["uuid"]],
                ),
                item["check"] + "_below_floor",
            )
        else:
            reserve("drill", item, item["check"])
    for item in drill["solder_land_hole_contacts"]:
        if not item["filled_and_capped"]:
            reserve("via_finish", item, "finish_unverified")
    assembly = assembly_layers.audit(
        board, mask_web_review_mm=profile.get("mask_web_review_mm", assembly_layers.DEFAULT_WEB_MM)
    )
    reports.append(assembly)
    _save(out / "assembly-layers.json", assembly)
    result["assembly_layers"] = dict(
        summary=assembly["summary"], report=str(out / "assembly-layers.json")
    )
    scope["assembly_layers"] = "assessed" if assembly["complete"] else "incomplete"
    for item in assembly["findings"]:
        add("fabrication", item)
    for failure in assembly["unresolved"]:
        item = failure.get("item", {})
        add(
            "fabrication",
            dict(
                failure,
                uuid=item.get("uuid"),
                id=item.get("ref"),
                layer=failure.get("layer") or failure["side"],
                severity="blocking",
            ),
            "assembly_layers_incomplete",
        )
    plating = pad_plating.audit(
        board, review_mm=profile.get("pad_plating_review_mm", pad_plating.DEFAULT_REVIEW_MM)
    )
    reports.append(plating)
    _save(out / "pad-plating.json", plating)
    result["pad_plating"] = dict(summary=plating["summary"], report=str(out / "pad-plating.json"))
    scope["pad_plating"] = "assessed" if plating["complete"] else "incomplete"
    # Keep expected contacts in the board report only. The trial comparator
    # counts every reserve as a finding, even when a bore is now enclosed.
    for item in plating["observations"]:
        if item["review_required"]:
            add("fabrication", item)
    for failure in plating["unresolved"]:
        add("fabrication", dict(failure, severity="blocking"), "pad_plating_incomplete")
    for group in ("planar", "cross_layer"):
        for item in loops.get(group, []):
            add("craft", item, group + "_loop")
    for item in (craft.get("series_foldbacks") or {}).get("candidates", []):
        if item["status"] == "series":
            add("craft", item, "interlayer_series_foldback")
        elif item["status"] == "unverified":
            add("craft", item, "interlayer_foldback_unverified")
    for item in craft.get("power_contours", {}).get("findings", []):
        add("contour", item)
    for item in detail["bends"]:
        add("craft", item, "abrupt_bend")
    for item in detail["departures"]:
        if item["review"]:
            add("craft", item, "acute_departure")
    for item in _route_limits(k.LoadBoard(str(board)), profile):
        add("route", item)
    if profile.get("route_limits"):
        scope["route_limits"] = "assessed"
    requested = set(profile.get("required_pour_connections", []))
    connections = fills.get("connections", [])
    for name in sorted(requested - {c["id"] for c in connections}):
        add("pour", dict(id=name), "missing_required_connection")
    for row in connections:
        if (
            not row.get("continuous")
            or not row.get("meets_requested_fill_fraction")
            or row.get("meets_neck_screen") is False
        ):
            add("pour", row, "connection_or_width_failed")
    if connections or requested or pour_profile is not None:
        scope["pours"] = "assessed" if connections and fills["complete"] else "incomplete"
        if not connections:
            add("pour", {}, "empty_endpoint_scope")
    if not fills["complete"]:
        scope["pours"] = "incomplete"
        unknown = [
            row
            for row in fills.get("fields", [])
            if row["status"] not in ("measured", "no_authored_pour")
        ]
        for row in unknown or [dict(error=fills.get("error"))]:
            add("pour", row, "unverified_fill")
    for row in fills.get("fields", []):
        if row.get("component_count") == 0 or (row.get("significant_component_count") or 0) > 1:
            add("pour", row, "empty_or_fragmented_field")
    if "returns" in profile:
        ret = audit_return_paths(board, profile["returns"])
        reports.append(ret)
        _save(out / "return-paths.json", ret)
        summary = ret["summary"]
        result["return_paths"] = dict(summary=summary, report=str(out / "return-paths.json"))
        scope["returns"] = (
            "assessed" if summary["projected_runs"] and ret["complete"] else "incomplete"
        )
        if not summary["projected_runs"] or summary["via_without_distinct_planar_layers"]:
            add("return", summary, "incomplete_signal_coverage")
        if design and design.get("returns"):
            from .design_native import SIGNAL

            declared = {v["net"] for v in design["connections"].values() if v["role"] in SIGNAL}
            covered = {row["net"] for row in ret["projected_runs"]}
            for net in sorted(declared - covered):
                scope["returns"] = "incomplete"
                add("return", dict(net=net), "incomplete_signal_coverage")
        for row in ret["transitions"]:
            for reason in row["review_reasons"]:
                add("return", row, reason)
        declared_returns = (design or {}).get("declaration", {}).get("returns", {})
        for row in ret["projected_runs"]:
            if row["status"] != "covered":
                location = next((g["at_mm"] for g in row["gaps"]), None)
                item = dict(row, at_mm=location)
                if row["status"] == "reference_anchor_open":
                    bank = declared_returns.get("groups", {}).get(
                        row["return_group"], declared_returns
                    )
                    item["anchor_pins"] = bank.get("anchors", {}).get(row["reference"][1], [])
                add("return", item, row["status"])
    from .pour_flow import queue_rows

    lanes = fills.get("power_lanes", {})
    scope["power_lanes"] = lanes.get("coverage", "unassessed")
    scope["sheet_current"] = lanes.get("electrical_status", "unassessed")
    advisory = list(lanes.get("advisories", []))
    for observed in lanes.get("fields_by_mode", []):
        advisory.extend(queue_rows([observed], "external/" + observed["mode"], False))
    scope["thermal_modes"] = "unassessed"
    if "thermal_modes" in profile:
        from .thermal import screen

        thermal = screen(board, profile["thermal_modes"], out, design=design, pour_report=fills)
        reports.append(thermal)
        result["thermal"] = thermal
        scope["thermal_modes"] = "assessed" if thermal["field_checks_passed"] else "incomplete"
        for details in json.loads(Path(thermal["report"]).read_text())["modes"]:
            mode, verdict = details["id"], details["verdict"]
            usable = [q for q in details["mesh"]["runs"] if q["usable"]]
            if usable and usable[-1].get("sheet_status") == "diagnostic":
                scope["sheet_current"] = "diagnostic"
                advisory.extend(queue_rows(usable[-1]["sheet_observations"], mode,
                                           details["grid_convergence_verified"]))
            if verdict != "PASS":
                add(
                    "thermal",
                    dict(
                        id=mode,
                        field_status=details["field_status"],
                        issues=details["issues"],
                        unassessed_limits=details["unassessed_limits"],
                        mesh_errors=details["mesh"]["errors"],
                        dropped=details["dropped"],
                    ),
                    "thermal_" + verdict.lower(),
                )
    for item in advisory:
        add("pour", item)
        rows[-1].update(advisory_only=True, priority=2)
    if "low_speed" in profile:
        import cec_manhattan_audit

        low = cec_manhattan_audit.audit(board, profile["low_speed"])
        reports.append(low)
        _save(out / "manhattan.json", low)
        scope["low_speed"] = "assessed"
        for item in low["findings"]:
            add("low_speed", item, item["status"])
    if any(r["board_sha256"] != identity for r in reports) or sha(board) != identity:
        raise ValueError("Review evidence does not match the checked board")
    rows.sort(key=order)
    plan = list(group_actions(rows))
    binding = result.get("design_intent") or {}
    policy = _digest(
        [
            profile,
            pour_profile,
            craft.get("policy_identity"),
            local["settings"],
            binding.get("profile_sha256"),
            binding.get("product_policy_sha256"),
        ]
    )
    result["inventory_review"] = dict(Counter(q["group"] for q in inventory))
    queue = dict(
        inventory=inventory,
        board_sha256=identity,
        policy_sha256=policy,
        design_intent=binding,
        routing_plan=list(routing.values()),
        profile=profile,
        pour_profile=pour_profile,
        scope=scope,
        rows=rows,
        release_authority=False,
    )
    _save(out / "repair-queue.json", queue)
    _save(
        out / "repair-plan.json",
        dict(board_sha256=identity, policy_sha256=policy, actions=plan, release_authority=False),
    )
    write_table(
        out / "repair-queue.csv",
        "id priority site group rule net layer xy_mm roles connections protected native_ids action board_sha256 advisory_only".split(),
        (dict(row, board_sha256=identity) for row in rows),
    )
    write_table(
        out / "repair-plan.csv",
        "priority group rule nets layers detail action xy_mm protected witness_count target_ids board_sha256 advisory_only".split(),
        (dict(row, board_sha256=identity) for row in plan),
    )
    state = (
        "findings" if any(not q.get("advisory_only") for q in rows)
        or inventory or not craft.get("craft_ok") else "checked_declared_scope"
    )
    result.update(
        review_state=state,
        design_review_required=scope["design"] != "assessed"
        or any(r["group"] == "intent" for r in rows),
        review_required=state == "findings" or scope["design"] != "assessed",
        review_scope=scope,
        repair_plan=dict(
            count=len(plan),
            report=str(out / "repair-plan.json"),
            csv=str(out / "repair-plan.csv"),
            first=[
                dict(rule=r["rule"], nets=r["nets"][:3], detail=str(r["detail"])[:150])
                for r in plan[:3]
            ],
        ),
        repair_queue=dict(
            count=len(rows),
            advisory_count=len(advisory),
            sites=len({r["site"] for r in rows}),
            by_priority=dict(Counter(str(r["priority"]) for r in rows)),
            by_rule=dict(Counter(q["rule"] for q in rows)),
            report=str(out / "repair-queue.json"),
            csv=str(out / "repair-queue.csv"),
        ),
    )
    if state == "findings":
        result["outstanding_checks"].append("resolve or disposition the engineering repair queue")


def _native_findings(folder):
    from cec_stage_admission import _canonical_identity

    drc = json.loads((folder / "drc.json").read_text())
    groups = {
        name: drc.get(name, []) for name in ("violations", "unconnected_items", "schematic_parity")
    }
    if (folder / "erc.json").exists():
        erc = json.loads((folder / "erc.json").read_text())
        groups["erc"] = [item for sheet in erc["sheets"] for item in sheet["violations"]]
    return Counter(
        (group, item.get("severity"), _canonical_identity(item))
        for group, items in groups.items()
        for item in items
    )


def _trim(board, before, selected, frozen):
    import pcbnew as k

    matches = [
        row
        for row in before["rows"]
        if row["id"] == selected and row["rule"] == "trace_overshoot_stub"
    ]
    if len(matches) != 1:
        raise ValueError("Expected exactly one current exposed tip witness")
    item = matches[0]["evidence"]
    if before["design_intent"].get("profile_sha256") or before["design_intent"].get("product"):
        if not any(r["net"] == item["net"] and r["allow_trim"] for r in before["routing_plan"]):
            raise ValueError(
                "This design did not authorize automatic tip removal on " + item["net"]
            )
    native = k.LoadBoard(str(board))
    tracks = [t for t in native.GetTracks() if t.m_Uuid.AsString() == item["track_uuid"]]
    if (
        len(tracks) != 1
        or tracks[0].GetClass() != "PCB_TRACK"
        or tracks[0].IsLocked()
        or item["locked"]
    ):
        raise ValueError("A single unlocked straight trace is required")
    track = tracks[0]
    terminal = tuple(round(x * 1e6) for x in item["terminal_mm"])
    join = tuple(round(x * 1e6) for x in item["at_mm"])
    start = track.GetStart()
    end = track.GetEnd()
    endpoints = [(start.x, start.y), (end.x, end.y)]
    if (
        terminal not in endpoints
        or terminal == join
        or track.GetNetname() != item["net"]
        or track.GetLayerName() != item["layer"]
    ):
        raise ValueError("Trial no longer matches the selected trace")
    if join in endpoints:
        native.Remove(track)
    elif endpoints[0] == terminal:
        track.SetStart(k.VECTOR2I(*join))
    else:
        track.SetEnd(k.VECTOR2I(*join))
    if not k.SaveBoard(str(frozen), native):
        raise ValueError("Could not save trial trim")


def _preserved_contacts(board):
    import pcbnew as k
    from cec_thermal_overlay import _polyset_signature

    b = k.LoadBoard(str(board))
    outline = k.SHAPE_POLY_SET()
    if not b.GetBoardPolygonOutlines(outline, False):
        raise ValueError("A closed outline is required to compare trials")
    pads = sorted(
        (
            p.m_Uuid.AsString(),
            p.GetParentFootprint().GetReference(),
            p.GetNumber(),
            p.GetNetname(),
            list(p.GetPosition()),
            list(p.GetSize()),
            list(p.GetDrillSize()),
            p.GetOrientationDegrees(),
            int(p.GetShape()),
            p.GetLayerSet().FmtHex(),
        )
        for p in b.GetPads()
    )
    layers = list(b.GetEnabledLayers().CuStack())
    locks = {
        t.m_Uuid.AsString(): (
            t.GetClass(),
            t.GetNetname(),
            t.GetLayer(),
            list(t.GetStart()),
            list(t.GetEnd()),
            # KiCad 10 returns zero for a via width without a layer.
            tuple((lid, t.GetWidth(lid), t.FlashLayer(lid)) for lid in layers if t.IsOnLayer(lid))
            if isinstance(t, k.PCB_VIA)
            else t.GetWidth(),
            list(t.GetMid()) if isinstance(t, k.PCB_ARC) else None,
            (t.GetDrillValue(), t.TopLayer(), t.BottomLayer(), int(t.GetViaType()))
            if isinstance(t, k.PCB_VIA)
            else None,
        )
        for t in b.GetTracks()
        if t.IsLocked()
    }
    from cec_hf_channel import board_stack
    from cec_component_jumper_metadata import read_native

    return (
        board_stack(board),
        [b.GetLayerName(lid) for lid in layers],
        read_native(b),
        sorted((fp.GetReference(), fp.IsDNP()) for fp in b.GetFootprints()),
        b.GetCopperLayerCount(),
        b.GetDesignSettings().GetBoardThickness(),
        _polyset_signature(outline),
        pads,
        locks,
    )


def _trial_counts(queue):
    """Lane observations can neither admit a proposal nor veto an improvement."""
    required, advisory = Counter(), Counter()
    for row in queue["rows"] + queue["inventory"]:
        bucket = advisory if row.get("advisory_only") else required
        bucket[row["id"]] += 1
    return required, advisory


def trial(workspace, args, out):
    """Test the proposed board in isolation. A refused trial never moves HEAD."""
    from .receiving import bulk_receive
    from .sessions import revision, snapshot, store_for

    session, parent = args["session"], args["expected_revision"]
    store = store_for(workspace, session)
    if revision(store) != parent:
        raise ValueError("Stale trial parent")
    frozen = out / "proposal.kicad_pcb"
    if "trim_id" not in args:
        candidate = native_path(args["board"], workspace)
        if candidate.suffix != ".kicad_pcb":
            raise ValueError("A native trial board is required")
        frozen.write_bytes(candidate.read_bytes())
    options = dict(args, revision=parent)

    def measure(folder, test=None):
        folder.mkdir()
        result = bulk_receive(workspace, options, folder, trial_board=test)
        _save(folder / "receive.json", result)
        queue = json.loads(Path(result["repair_queue"]["report"]).read_text())
        return result, queue, _native_findings(folder)

    old, before, prior = measure(out / "baseline")
    if "trim_id" in args:
        _trim(old["board"], before, args["trim_id"], frozen)
    new, after, current = measure(out / "trial", frozen)
    if (
        old["revision"] != parent
        or new["input_board_sha256"] != sha(frozen)
        or new["checked_board_sha256"] != sha(new["board"])
        or before["policy_sha256"] != after["policy_sha256"]
    ):
        raise ValueError("Trial inputs, review policy or checked geometry changed")
    a, previous_advisories = _trial_counts(before)
    b, current_advisories = _trial_counts(after)
    reasons = []
    changes = None
    if before["design_intent"].get("profile_sha256") or before["design_intent"].get("product"):
        from .design import authorized_changes

        changes = authorized_changes(old["board"], new["board"], before["routing_plan"])
        if changes["outside_edit_scope"] or changes["rule_area_changed"]:
            reasons.append("outside_declared_edit_scope")
        if after["design_intent"]["coverage"] != "declared_scope" or any(
            r["group"] == "intent" for r in after["rows"]
        ):
            reasons.append("design_requirements_unresolved")
    if _preserved_contacts(old["board"]) != _preserved_contacts(new["board"]):
        reasons.append("terminals_outline_stack_or_locks_changed")
    targets = {args["trim_id"]} if "trim_id" in args else set(args.get("target_ids", ()))
    if targets - set(a) or targets & set(b):
        reasons.append("target_absent_before_or_persisting")
    if current - prior:
        reasons.append("new_native_findings")
    if new["state"] != "native_checks_passed":
        reasons.append("native_checks_incomplete_or_failed")
    if b - a:
        reasons.append("new_engineering_findings")
    # Losing a reference check or an entire selected connection must not
    # look like a repair just because the corresponding report row vanished.
    if old["review_scope"] != new["review_scope"] and any(
        k not in ("power_lanes", "sheet_current")
        and new["review_scope"][k] == "unassessed" and status != "unassessed"
        for k, status in old["review_scope"].items()
    ):
        reasons.append("review_scope_lost")

    def selected_signals(result):
        if "return_paths" not in result:
            return set()
        evidence = json.loads(Path(result["return_paths"]["report"]).read_text())
        return {row["net"] for row in evidence["projected_runs"]}

    if selected_signals(old) - selected_signals(new):
        reasons.append("signal_reference_coverage_lost")
    if (
        not new["route_craft"]["complete"]
        or not new["pour_fill"]["complete"]
        or not new["drill_margin"]["summary"]["complete"]
        or "incomplete" in after["scope"].values()
        or any(
            row["rule"]
            in {
                "missing_required_connection",
                "craft_incomplete",
                "empty_endpoint_scope",
                "incomplete_signal_coverage",
            }
            for row in after["rows"]
        )
    ):
        reasons.append("review_incomplete")
    if not (a - b or prior - current):
        reasons.append("no_demonstrated_improvement")
    if old["board_sha256"] == new["board_sha256"]:
        reasons.append("no_board_change")
    result = dict(
        session=session,
        parent=parent,
        revision=parent,
        accepted=False,
        design_changes=changes,
        state="trial_rejected",
        reasons=reasons,
        added=list((b - a).elements()),
        disappeared=list((a - b).elements()),
        persisting=list((a & b).elements()),
        advisories_added=list((current_advisories - previous_advisories).elements()),
        advisories_disappeared=list((previous_advisories - current_advisories).elements()),
        native_introduced=list((current - prior).elements()),
        native_disappeared=list((prior - current).elements()),
        review_scope=after["scope"],
        checked_board_sha256=new["checked_board_sha256"],
        baseline_sha256=before["board_sha256"],
        baseline_queue=old["repair_queue"],
        trial_queue=new["repair_queue"],
        intent=args["intent"],
        proposal_sha256=sha(frozen),
        release_authority=False,
    )
    if not reasons:
        # Commit the input whose independent refill was checked. Reopening a
        # revision preserves its source hash and each receive has its own hash.
        draft = snapshot(
            workspace,
            dict(
                session=session, expected_revision=parent, board=str(frozen), intent=args["intent"]
            ),
            out,
        )
        result.update(state="private_improvement", revision=draft["revision"], accepted=True)
    _save(out / "trial.json", result)
    return result
