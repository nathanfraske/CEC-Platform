"""Receive completed Kelvin geometry using absolute native candidate evidence.

This is a scoped copper/isolation receiver. Native DRC, sense locality/layer
constraints, current/thermal and return-path receivers remain mandatory.
Inherited physical debt is never upgraded into a Kelvin qualification.
"""
from __future__ import annotations

import json

from .identity import require


def _literal(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _lineage(report):
    rows = report["lineage"]["details"]
    require(report["lineage"]["inputs"] == len(rows)
            and report["lineage"]["resolved"] == len(rows)
            and all(row.get("ok") is True for row in rows),
            "completed_kelvin_resolved_full_lineage_required")
    result = {row["ref"]: {key: row[key] for key in
              ("ref", "device", "pins", "input_nets", "selected", "ok")} for row in rows}
    require(len(result) == len(rows), "completed_kelvin_duplicate_input")
    return result


def native_delta(source, candidate, boards):
    """Derive affected nets from native material, never caller declarations.

    A footprint change affects all its connected nets. A changed drill or
    board-wide material setting affects every leg, because the cut model
    subtracts the board's complete physical hole inventory.
    """
    import cec_additive_route_receiving as native
    import cec_copper_echo as syntax
    import pcbnew

    parsed = [native._nodes(path) for path in (source, candidate)]
    old, new = [nodes for _, nodes in parsed]
    changed = {uid for uid in old.keys() | new.keys() if uid not in old or uid not in new
               or syntax._freeze(old[uid]) != syntax._freeze(new[uid])}
    nets, global_material = set(), False
    for board, nodes in zip(boards, (old, new)):
        tracks = {str(item.m_Uuid.AsString()): item for item in board.GetTracks()}
        zones = {str(item.m_Uuid.AsString()): item for item in board.Zones()}
        footprints = {str(item.m_Uuid.AsString()): item for item in board.GetFootprints()}
        drawings = {str(item.m_Uuid.AsString()): item for item in board.GetDrawings()}
        for uid in changed & nodes.keys():
            if uid in tracks:
                item = tracks[uid]
                nets.add(str(item.GetNetname()))
                if item.GetClass() == "PCB_VIA":
                    global_material = True
            elif uid in zones:
                nets.add(str(zones[uid].GetNetname()))
            elif uid in footprints:
                pads = list(footprints[uid].Pads())
                nets.update(str(pad.GetNetname()) for pad in pads)
                if any(pad.HasHole() for pad in pads):
                    global_material = True
            elif uid in drawings:
                # Actual native non-copper labels/artwork cannot change the
                # copper or drill model. Retain their UUIDs in the audit;
                # either side becoming copper or an edge remains global.
                item = drawings[uid]
                if item.IsOnCopperLayer() or item.GetLayer() == pcbnew.Edge_Cuts:
                    global_material = True
            else:
                # Edges and unrecognized material are conservatively global.
                global_material = True

    def residue(root, nodes):
        ids = {id(node) for node in nodes.values()}
        return syntax._freeze([node for node in root if id(node) not in ids])

    if residue(*parsed[0]) != residue(*parsed[1]):
        global_material = True
    return dict(modified_nets=sorted(nets - {""}), all_legs_affected=global_material,
                changed_native_uuids=sorted(changed))


def _native_contacts(boards, lineage):
    """Compare actual contact identity while allowing all qualified positions."""
    import cec_force_sense_evidence as sense
    import cec_sense_topology as topology

    terminals = set()
    anchor_nets = set()
    for row in lineage.values():
        for segment in topology.placement_segments(row):
            for end in ("start", "end"):
                terminals.add((segment[end]["ref"], segment[end]["pad"], segment["net"]))
        for leg in ("p", "n"):
            anchor_nets.add(row["selected"][leg]["anchor_net"])
    inventories = []
    for board in boards:
        contacts = {}
        physical = set()
        for fp in board.GetFootprints():
            for pad in fp.Pads():
                key = (str(fp.GetReference()), str(pad.GetNumber()), str(pad.GetNetname()))
                if key not in terminals and key[2] not in anchor_nets:
                    continue
                identity = sense._pad_identity(pad)
                uuid = identity["uuid"]
                require(uuid not in physical, "completed_kelvin_ambiguous_native_contact")
                physical.add(uuid)
                identity.pop("position_nm")
                # One logical terminal can have several distinct physical
                # pads. Preserve every native UUID without asserting any
                # copper connection between those same-numbered pads.
                contacts.setdefault(key, {})[uuid] = identity
        require(terminals <= contacts.keys(), "completed_kelvin_missing_native_contact")
        inventories.append(contacts)
    require(inventories[0] == inventories[1], "completed_kelvin_physical_contact_identity_changed")


def receive(before, after, *, boards, delta):
    """Accept qualified candidate legs; preserve only untouched scoped debt.

    Input reports must be full saved-source shard joins, received independently
    by replay_pair. A source contour or departure need not pass to repair it.
    No pre-change contour, coordinate, track UUID or graph count is frozen on
    a positively qualified changed leg.
    """
    import cec_force_sense_evidence as sense
    import cec_sense_topology as topology

    result = dict(schema=1, scope="completed_candidate_native_kelvin_copper_v1",
                  ok=False, complete=False, qualified_legs=[], inherited_debt=[],
                  preserved_legs=[], errors=[], native_delta=delta,
                  full_kelvin_qualification=False, inherited_faults_qualified=False,
                  release_authority=False,
                  required_independent_constraints=["kelvin-sense-fcu-no-via",
                      "kelvin-sense-adjacent-shunt", "kelvin-sense-from-inner-pad"],
                  native_clearance_and_return_receivers_required=True)
    try:
        for report in (before, after):
            check = sense.compare_contact_preservation(report, report)
            require(check.get("comparison_complete") is True and check.get("same_evidence") is True
                    and report.get("stop") is None and not report.get("errors")
                    and report.get("loaded_board_identity_verified") is True
                    and report.get("source_unchanged") is True and report.get("code_unchanged") is True
                    and report.get("sharded_replay", {}).get("full_exact_coverage_join") is True,
                    "completed_kelvin_full_native_join_required")
        lineage = _lineage(after)
        require(_literal(_lineage(before)) == _literal(lineage),
                "completed_kelvin_semantic_lineage_changed")
        require(_literal(before["geometry_policy"]) == _literal(after["geometry_policy"]),
                "completed_kelvin_geometry_policy_changed")
        require(_literal(before["declared_pairs"]) == _literal(after["declared_pairs"]),
                "completed_kelvin_declared_pairs_changed")
        _native_contacts(boards, lineage)

        categories = ("same_net_connectivity", "inner_departure", "clipped_isolation", "shunt_pad_omitted")
        expected_legs = {(ref, leg) for ref in lineage for leg in ("p", "n")}
        require(len(expected_legs) <= 2 * sense.MAX_INPUTS, "completed_kelvin_leg_bound")
        segments = [dict(segment, input_ref=ref) for ref, row in lineage.items()
                    for segment in topology.placement_segments(row)]
        for report in (before, after):
            for category in categories[:3]:
                packet = report[category]
                expected = len(segments) if category == "same_net_connectivity" else len(expected_legs)
                require(_literal(packet) == _literal(sense._coverage(
                    packet["details"], expected, unresolved_inputs=0)),
                    "completed_kelvin_coverage_mismatch:" + category)
            for category in categories[1:]:
                keys = [(row["input_ref"], row["leg"]) for row in report[category]["details"]]
                require(len(keys) == len(set(keys)) and set(keys) == expected_legs,
                        "completed_kelvin_full_leg_denominator_required")

        changed = set(delta["modified_nets"])
        typed_nets = {row["net"] for row in segments}
        typed_nets.update(row["selected"][leg]["anchor_net"] for row in lineage.values()
                          for leg in ("p", "n"))
        untyped_nets = {net for pair in after["declared_pairs"] for net in pair} - typed_nets
        require(not (untyped_nets & changed)
                and not (untyped_nets and delta["all_legs_affected"]),
                "completed_kelvin_changed_declared_net_without_typed_absolute_coverage")
        for key in sorted(expected_legs):
            selected = lineage[key[0]]["selected"][key[1]]
            anchor_net = selected["anchor_net"]
            leg_segments = [row for row in segments if (row["input_ref"], row["leg"]) == key]
            nets = {row["net"] for row in leg_segments} | {anchor_net}

            def rows(report, category):
                return [row for row in report[category]["details"]
                        if (row["input_ref"], row["leg"]) == key]

            affected = delta["all_legs_affected"] or bool(nets & changed)
            if affected:
                admission = sense.admit_changed_net(after, after, anchor_net, input_legs=[key])
                require(admission.get("ok") is True and admission.get("applicable") is True
                        and admission.get("checked") == 1,
                        "completed_kelvin_candidate_absolute_admission_refused:" + _literal(admission))
                import cec_kelvin_copper_cut as cut
                proof = rows(after, "clipped_isolation")[0].get("native", {})
                require(type(proof.get("schema")) is int and proof["schema"] == 1
                        and proof.get("scope") == cut.SCOPE
                        and type(proof.get("approximation_error_nm")) is int
                        and proof["approximation_error_nm"] == cut.ERROR_NM
                        and type(proof.get("numerical_guard_nm")) is int
                        and proof["numerical_guard_nm"] == cut.GUARD_NM,
                        "completed_kelvin_candidate_cut_model_required")
                result["qualified_legs"].append(dict(input_ref=key[0], leg=key[1], net=anchor_net,
                                                      candidate_admission=admission))
            else:
                for category in categories:
                    old, new = rows(before, category), rows(after, category)
                    if category == "clipped_isolation":
                        check = sense.compare_clipped_isolation(sense._coverage(old, 1), sense._coverage(new, 1))
                        equal = check["comparison_complete"] and check["same_evidence"]
                    else:
                        equal = _literal(old) == _literal(new)
                    require(equal, "completed_kelvin_untouched_evidence_changed:" + category)
                result["preserved_legs"].append(dict(input_ref=key[0], leg=key[1], net=anchor_net))
                for category in categories[:3]:
                    for row in rows(after, category):
                        if row.get("ok") is not True:
                            result["inherited_debt"].append(dict(category=category, input_ref=key[0],
                                leg=key[1], net=row["net"], ok=row.get("ok"), status=row.get("status"),
                                reason=row.get("reason") or row.get("native", {}).get("reason")))

        # The legacy triple checker is a separate diagnostic; unknown/partial
        # coverage cannot substitute for typed clipped proofs. Real faults on
        # changed nets block, while exact untouched faults stay explicit.
        prior, current = before["legacy_topology"], after["legacy_topology"]
        old_faults, new_faults = set(prior.get("fault_nets", [])), set(current.get("fault_nets", []))
        require(not (new_faults - old_faults) and not (new_faults & changed)
                and not (new_faults and delta["all_legs_affected"]),
                "completed_kelvin_legacy_topology_fault_on_changed_material")
        if not result["qualified_legs"]:
            require(_literal(prior) == _literal(current),
                    "completed_kelvin_unqualified_legacy_diagnostic_changed")
        result["legacy_diagnostic"] = current
        result["inherited_legacy_fault_nets"] = sorted(new_faults)
        result.update(ok=True, complete=True)
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError) as exc:
        result["errors"].append(str(exc))
    return result
