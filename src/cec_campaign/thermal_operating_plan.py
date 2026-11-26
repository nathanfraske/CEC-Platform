"""Coherent operating currents, separate from immutable conductor ratings.

This is admission of supplied data, not load synthesis or thermal qualification.
The caller supplies topology exported from the native artifact/source authority;
plans cannot redefine endpoints, mux pins, serial links or source capacities.
Unknown allocations block admission. No fraction-of-rating or cooling defaults.
"""
from __future__ import annotations

import hashlib
import json
import math


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
        allow_nan=False).encode()).hexdigest()


def _check(ok, reason):
    if not ok:
        raise ValueError(reason)


def _amps(value):
    _check(type(value) in (int, float) and math.isfinite(value) and value >= 0,
        'finite_nonnegative_current_required')
    return float(value)


def _same(a, b):
    return math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-9)


def validate_operating_plan(plan, *, design_ratings, topology, authority_inputs,
                            artifact_sha256):
    """Return an admitted snapshot or raise ValueError; inputs are never changed.

    Topology schema 1 has ``nets`` with exact ``sources``/``sinks`` terminal IDs
    (e.g. ``U73:7``), ``muxes`` with input/output terminal lists, ``serial``
    equal-current links, and ``source_budgets`` mapping budget ID to terminals
    and max_A. A scenario supplies every net, including explicit zero-current
    inactive branches, each terminal allocation, every budget draw, and every
    mux selection (one native input ID or null for off). Multiple output pads
    belong to one output domain and their allocations are summed once.

    Source capacities are upper bounds, not assigned loads. Converters require
    separate source-authorized input/output allocations, not equal-current
    serial links. Neither this validator nor mux loss bounds invent them.
    """
    _check(type(plan) is dict and plan.get('schema') == 1, 'operating_plan_schema_required')
    _check(type(topology) is dict and topology.get('schema') == 1, 'native_topology_schema_required')
    _check(type(artifact_sha256) is str and len(artifact_sha256) == 64
        and all(c in '0123456789abcdef' for c in artifact_sha256), 'artifact_digest_required')
    _check(type(authority_inputs) is dict and bool(authority_inputs)
        and all(type(k) is str and type(v) is str and len(v) == 64
            and all(c in '0123456789abcdef' for c in v)
            for k, v in authority_inputs.items()), 'complete_authority_digests_required')
    expected = dict(artifact_sha256=artifact_sha256,
        design_ratings_sha256=_digest(design_ratings),
        topology_sha256=_digest(topology), authority_inputs_sha256=_digest(authority_inputs))
    _check(plan.get('binding') == expected, 'operating_plan_authority_or_ratings_changed')
    _check(type(plan.get('plan_id')) is str and bool(plan['plan_id']), 'operating_plan_id_required')
    _check(plan.get('missing_allocations') == [], 'operating_allocation_unresolved')
    nets = topology.get('nets')
    _check(type(nets) is dict and bool(nets), 'native_net_inventory_required')
    _check(type(design_ratings) is dict and set(nets) <= set(design_ratings),
        'native_nets_missing_immutable_ratings')
    for value in design_ratings.values():
        _amps(value)
    terminal_net, directions = {}, {}
    for net, row in nets.items():
        for key in ('sources', 'sinks'):
            ids = row.get(key)
            _check(type(ids) is list and bool(ids) and len(ids) == len(set(ids)),
                'exact_native_terminal_inventory_required')
            for terminal in ids:
                _check(type(terminal) is str and bool(terminal) and terminal not in terminal_net,
                    'native_terminal_duplicate_or_ambiguous')
                terminal_net[terminal], directions[terminal] = net, key
    muxes = topology.get('muxes')
    serial = topology.get('serial')
    budgets = topology.get('source_budgets')
    _check(type(muxes) is dict and type(serial) is list and type(budgets) is dict
        and bool(budgets), 'complete_flow_topology_required')
    modeled_inputs, modeled_outputs, external = set(), set(), set()
    for mux in muxes.values():
        ins, outs = mux.get('inputs'), mux.get('outputs')
        _amps(mux.get('quiescent_max_A'))
        _amps(mux.get('standby_max_A'))
        _check(type(ins) is list and len(ins) >= 2 and len(ins) == len(set(ins))
            and type(outs) is list and bool(outs) and len(outs) == len(set(outs))
            and all(directions.get(x) == 'sinks' for x in ins)
            and all(directions.get(x) == 'sources' for x in outs)
            and len({terminal_net[x] for x in outs}) == 1,
            'native_mux_pin_roles_required')
        _check(not (modeled_inputs.intersection(ins) or modeled_outputs.intersection(outs)),
            'duplicate_flow_element_terminal')
        modeled_inputs.update(ins); modeled_outputs.update(outs)
    for link in serial:
        incoming, outgoing = link.get('input'), link.get('output')
        _check(directions.get(incoming) == 'sinks' and directions.get(outgoing) == 'sources'
            and incoming not in modeled_inputs and outgoing not in modeled_outputs,
            'native_serial_terminal_roles_required')
        modeled_inputs.add(incoming); modeled_outputs.add(outgoing)
    for row in budgets.values():
        ids = row.get('terminals')
        _amps(row.get('max_A'))
        _check(type(ids) is list and bool(ids) and len(ids) == len(set(ids))
            and all(directions.get(x) == 'sources' and x not in modeled_outputs
                and x not in external for x in ids), 'exact_external_source_inventory_required')
        external.update(ids)
    _check(external | modeled_outputs == {x for x, d in directions.items() if d == 'sources'},
        'source_budget_coverage_incomplete')
    scenarios = plan.get('scenarios')
    _check(type(scenarios) is list and bool(scenarios), 'operating_scenarios_required')
    seen, snapshots = set(), []
    for scenario in scenarios:
        sid = scenario.get('operating_scenario_id')
        _check(type(sid) is str and bool(sid) and sid not in seen, 'unique_operating_scenario_id_required')
        seen.add(sid)
        _check('confirmation_index' not in scenario, 'confirmation_is_not_operating_mode')
        _check(scenario.get('missing_allocations') == [], 'operating_allocation_unresolved')
        currents = scenario.get('net_currents_A')
        allocations = scenario.get('terminal_currents_A')
        selections = scenario.get('mux_selection')
        quiescent = scenario.get('mux_quiescent_A')
        standby = scenario.get('mux_standby_A')
        draws = scenario.get('source_draw_A')
        _check(type(currents) is dict and set(currents) == set(nets), 'complete_net_currents_required')
        _check(type(allocations) is dict and set(allocations) == set(terminal_net),
            'complete_terminal_allocations_required')
        _check(type(selections) is dict and set(selections) == set(muxes), 'complete_mux_selections_required')
        _check(type(quiescent) is dict and set(quiescent) == set(muxes), 'complete_mux_quiescent_currents_required')
        _check(type(standby) is dict and set(standby) == set(muxes), 'complete_mux_standby_currents_required')
        _check(type(draws) is dict and set(draws) == set(budgets), 'complete_source_draws_required')
        for value in allocations.values():
            _amps(value)
        for net, current in currents.items():
            amps = _amps(current)
            _check(amps <= design_ratings[net] + 1e-9, 'operating_current_exceeds_design_rating:' + net)
            for direction in ('sources', 'sinks'):
                _check(_same(sum(allocations[x] for x in nets[net][direction]), amps),
                    'net_terminal_current_not_conserved:' + net + ':' + direction)
        for ref, mux in muxes.items():
            selected = selections[ref]
            iq = _amps(quiescent[ref])
            _check(iq <= mux['quiescent_max_A'] + 1e-9, 'mux_quiescent_authority_exceeded:' + ref)
            auxiliary = standby[ref]
            _check(type(auxiliary) is dict and set(auxiliary) == set(mux['inputs']),
                'complete_mux_input_standby_allocations_required:' + ref)
            for terminal, current in auxiliary.items():
                _check(_amps(current) <= mux['standby_max_A'] + 1e-9
                    and current <= allocations[terminal] + 1e-9,
                    'mux_standby_authority_exceeded:' + ref)
            _check(selected is None or selected in mux['inputs'], 'native_mux_selection_required:' + ref)
            _check(all(_same(allocations[x], auxiliary[x]) for x in mux['inputs'] if x != selected),
                'mutually_exclusive_mux_inputs_active:' + ref)
            _check(_same(sum(allocations[x] for x in mux['outputs']) + iq,
                0. if selected is None else allocations[selected] - auxiliary[selected]),
                'mux_flow_not_conserved:' + ref)
        for link in serial:
            _check(_same(allocations[link['input']], allocations[link['output']]),
                'serial_flow_not_conserved:' + link['input'])
        for name, budget in budgets.items():
            draw = _amps(draws[name])
            _check(_same(draw, sum(allocations[x] for x in budget['terminals'])),
                'source_draw_allocation_not_conserved:' + name)
            _check(draw <= budget['max_A'] + 1e-9, 'source_budget_exceeded:' + name)
        snapshots.append(dict(operating_scenario_id=sid, scenario_sha256=_digest(scenario)))
    return dict(schema=1, admitted=True, plan_id=plan['plan_id'],
        plan_sha256=_digest(plan), binding=expected, scenarios=snapshots,
        thermal_qualified=False, conductor_ratings_unchanged=True,
        scope='declared_transport_graph_only', full_board_load_coverage_qualified=False)


def binding(*, design_ratings, topology, authority_inputs, artifact_sha256):
    """Construct only identity fields; does not admit any authority or currents."""
    return dict(artifact_sha256=artifact_sha256,
        design_ratings_sha256=_digest(design_ratings), topology_sha256=_digest(topology),
        authority_inputs_sha256=_digest(authority_inputs))


def confirmation_binding(admission, operating_scenario_id, confirmation_index):
    """Two replays of one condition never become two operating modes."""
    _check(admission.get('admitted') is True, 'admitted_operating_plan_required')
    _check(type(confirmation_index) is int and confirmation_index >= 0, 'confirmation_index_required')
    rows = [r for r in admission['scenarios'] if r['operating_scenario_id'] == operating_scenario_id]
    _check(len(rows) == 1, 'admitted_operating_scenario_required')
    return dict(plan_sha256=admission['plan_sha256'], **rows[0], confirmation_index=confirmation_index)


def inspect_legacy_inputs(board_path, *, board_hint):
    """Read-only native/input gap report; never turn maxima into scenarios.

    Run this adapter in an externally bounded native leaf (10 seconds max).
    Manufacturer pin roles identify mux power inputs/outputs only; control pins
    are never reclassified as loads. Connections alone do not assign loads.
    """
    from pathlib import Path
    from cec_pipeline.legacy import bootstrap
    bootstrap()
    import pcbnew
    import cec_board_policy as policy
    import cec_device_power_roles as roles
    import cec_power_budget as power_budget
    import cec_thermal_contract as heat_contract
    import cec_thermal_overlay as overlay

    path = Path(board_path).resolve()
    board = pcbnew.LoadBoard(str(path))
    declaration = policy.load(str(path), board_hint=board_hint, required=True)
    params = declaration.get('params') or {}
    currents, stackup, endpoints, cooling = overlay.board_thermal_config(str(path), board_hint=board_hint)
    currents, endpoints = currents or {}, endpoints or {}
    muxes, attachments, gaps, native_power_inputs = {}, {}, [], []
    for fp in board.GetFootprints():
        if fp.IsDNP():
            continue
        ref = fp.GetReference()
        for pad in fp.Pads():
            if pad.GetNetname() in currents:
                attachments.setdefault(pad.GetNetname(), []).append(ref + ':' + str(pad.GetNumber()))
        model = roles.footprint_contract(fp)
        if model:
            for pad in fp.Pads():
                if model['pins'].get(str(pad.GetNumber())) == 'power_input':
                    native_power_inputs.append(dict(terminal=ref + ':' + str(pad.GetNumber()),
                        net=pad.GetNetname(), value=fp.GetValue(), manufacturer_source=model['source']))
        if not model or model['device_package'] != 'TPS2121 RUX':
            continue
        inputs, outputs = [], []
        for pad in fp.Pads():
            role = model['pins'].get(str(pad.GetNumber()))
            if role not in ('power_input', 'power_output'):
                continue
            net = pad.GetNetname()
            direction = 'refs_sink' if role == 'power_input' else 'refs_src'
            item = dict(terminal=ref + ':' + str(pad.GetNumber()), net=net,
                configured_current_A=currents.get(net),
                endpoint_ref_declared=ref in (endpoints.get(net, {}).get(direction) or []))
            (inputs if role == 'power_input' else outputs).append(item)
            if item['configured_current_A'] is None or not item['endpoint_ref_declared']:
                gaps.append(dict(kind='mux_transport_input_incomplete', ref=ref, **item))
        positive = [r for r in inputs if (r['configured_current_A'] or 0) > 0]
        if len(positive) > 1:
            gaps.append(dict(kind='mutually_exclusive_input_maxima_are_not_a_scenario', ref=ref,
                terminals=[r['terminal'] for r in positive]))
        available = [r['configured_current_A'] for r in inputs if r['configured_current_A'] is not None]
        output = list({r['configured_current_A'] for r in outputs if r['configured_current_A'] is not None})
        if available and len(output) == 1 and output[0] > max(available) + 1e-9:
            gaps.append(dict(kind='mux_output_maximum_exceeds_every_declared_input', ref=ref,
                output_A=output[0], largest_input_A=max(available)))
        muxes[ref] = dict(inputs=inputs, outputs=outputs, manufacturer_source=model['source'],
            control_pins_excluded=True)
    for net, row in endpoints.items():
        for key in ('refs_src', 'refs_sink'):
            refs = row.get(key) or []
            if len(refs) > 1:
                gaps.append(dict(kind='terminal_current_allocation_missing', net=net,
                    direction=key, refs=refs, aggregate_A=currents.get(net)))
        if row.get('refs_src_candidates') or row.get('refs_sink_candidates'):
            gaps.append(dict(kind='candidate_bank_needs_native_resolution_and_allocation', net=net))
    # An already-declared output source on a two-terminal serial element
    # establishes a continuation. Its other native net must not disappear
    # from the upstream sink map (e.g. a diode-fed held-logic branch).
    for fp in board.GetFootprints():
        if fp.IsDNP():
            continue
        pads = list(fp.Pads())
        if len(pads) != 2 or len({pad.GetNetname() for pad in pads}) != 2:
            continue
        ref = fp.GetReference()
        for pad in pads:
            downstream = pad.GetNetname()
            if ref not in (endpoints.get(downstream, {}).get('refs_src') or []):
                continue
            upstream = next(p.GetNetname() for p in pads if p.GetNetname() != downstream)
            if upstream in currents and ref not in (endpoints.get(upstream, {}).get('refs_sink') or []):
                gaps.append(dict(kind='unmapped_serial_branch_input', ref=ref,
                    upstream_net=upstream, downstream_net=downstream,
                    downstream_configured_A=currents.get(downstream), allocation_inferred=False))
    # Policies contain conductor geometry authorities, not guaranteed source
    # currents or a mode-dependent demand/branch-allocation declaration.
    gaps.extend([dict(kind='coherent_operating_scenarios_not_declared'),
        dict(kind='mode_specific_source_budgets_and_terminal_draws_not_declared'),
        dict(kind='mux_quiescent_and_downstream_branch_allocations_not_declared')])
    try:
        heat = heat_contract.from_board(str(path), board_hint=board_hint,
            transport_currents=currents, transport_endpoints=endpoints)
        heat_status = dict(returned=True, mapping_ok=heat.get('mapping_ok'),
            mux_transport_bounds=heat.get('mux_transport_bounds'),
            model_condition_issues=heat.get('model_condition_issues'),
            heat_contract_is_coherent_operating_plan=False)
    except ValueError as exc:
        heat_status = dict(returned=False, exception=str(exc), thermal_solve_started=False)
    authority_paths = [Path(declaration['source']), Path(overlay.__file__),
        Path(heat_contract.__file__), Path(roles.__file__)]
    return dict(schema=1, board_hint=board_hint, artifact=str(path),
        artifact_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        source_authority_sha256={str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in authority_paths},
        source_authority_digest_scope='observed policy and implementation inputs; not complete schematic/library closure',
        immutable_conductor_ratings=params.get('net_current_contracts') or {},
        source_current_contract_notes=params.get('net_current_contract_notes') or [],
        source_supply_consumer_allocations=params.get('supply_consumer_allocations') or [],
        existing_logic_power_budget=power_budget.budget(board_hint) if board_hint in power_budget.LOADS else None,
        configured_net_currents_A=currents, configured_endpoints=endpoints,
        native_mux_power_terminals=muxes,
        native_manufacturer_power_input_terminals=sorted(native_power_inputs, key=lambda row: row['terminal']),
        native_attachments_on_configured_nets={k: sorted(v) for k, v in attachments.items()},
        legacy_heat_contract_status=heat_status, gaps=gaps,
        operating_plan_admitted=False, no_new_loads_or_cooling_credit_assumed=True,
        production_temperature_qualified=False, release_authority=False)


def main(argv=None):
    import argparse
    from pathlib import Path
    parser = argparse.ArgumentParser(description='Report legacy/native operating-input gaps; no thermal solve.')
    parser.add_argument('--board', required=True)
    parser.add_argument('--board-hint', required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args(argv)
    report = inspect_legacy_inputs(args.board, board_hint=args.board_hint)
    Path(args.output).write_text(json.dumps(report, sort_keys=True, indent=2) + '\n')
    print(json.dumps(dict(output=args.output, gaps=len(report['gaps']),
        operating_plan_admitted=False, heat_contract=report['legacy_heat_contract_status'])))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
