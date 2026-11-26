"""Generic receiving of explicitly pinned thermal operating analysis inputs.

Board, device, net and mode choices are data. No board-name switch, load
synthesis, implicit mode, or substitution for immutable source policy.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .identity import digest, require
from .thermal_operating_plan import validate_operating_plan, confirmation_binding


def condition_identity(operating_plan, mode, confirmation_index):
    require(type(confirmation_index) is int and confirmation_index >= 0, 'confirmation_index_required')
    if operating_plan is None:
        require(mode is None, 'explicit_operating_plan_required_for_mode')
        return dict(operating_plan=None, operating_scenario_id=None, confirmation_index=confirmation_index)
    path = Path(operating_plan).resolve(strict=True)
    require(path.stat().st_size <= 1024 * 1024, 'bounded_operating_analysis_input_required')
    require(type(mode) is str and bool(mode), 'explicit_operating_scenario_id_required')
    return dict(operating_plan=str(path),
        operating_plan_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        operating_scenario_id=mode, confirmation_index=confirmation_index)


def operating_inputs(path, *, operating_plan, mode, confirmation_index=0):
    condition = condition_identity(operating_plan, mode, confirmation_index)
    declaration = json.loads(Path(condition['operating_plan']).read_text())
    required = declaration.get('required_operating_scenarios')
    require(declaration.get('schema') == 1 and type(required) is list and bool(required)
        and len(required) == len(set(required)) and set(declaration.get('modes', {})) == set(required)
        and mode in required and declaration.get('confirmations_per_scenario') == 2
        and declaration.get('expected_confirmation_count') == 2 * len(required)
        and confirmation_index in (0, 1), 'complete_two_by_N_operating_analysis_input_required')
    artifact_sha = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    require(artifact_sha == declaration.get('artifact_sha256'), 'operating_native_artifact_changed')
    row = declaration['modes'][mode]
    require(row.get('operating_scenario_id') == mode and row.get('positive_transport_budget_complete') is True
        and row.get('full_board_operating_plan_admitted') is False
        and type(row.get('missing_allocations')) is list and bool(row['missing_allocations']),
        'honest_declared_transport_only_analysis_scope_required')
    authorities = row['source_authority_sha256']
    require(type(authorities) is dict and 1 <= len(authorities) <= 1024,
        'bounded_operating_source_authority_required')
    total = 0
    for name, expected in authorities.items():
        if name == 'native-operating-electrode-banks':
            require(digest(row['native_terminal_binding']) == expected, 'native_operating_electrode_binding_changed')
        else:
            authority_path = Path(name).resolve(strict=True)
            total += authority_path.stat().st_size
            require(total <= 128 * 1024 * 1024
                and hashlib.sha256(authority_path.read_bytes()).hexdigest() == expected,
                'operating_source_authority_changed:' + name)
    plan = row['transport_operating_plan']
    require(len(plan['scenarios']) == 1 and plan['scenarios'][0]['operating_scenario_id'] == mode,
        'exact_pinned_operating_scenario_required')
    admission = validate_operating_plan(plan, design_ratings=row['immutable_design_ratings_A'],
        topology=row['declared_transport_graph'], authority_inputs=authorities, artifact_sha256=artifact_sha)
    scenario = plan['scenarios'][0]
    require(row['configured_currents'] == scenario['net_currents_A'], 'solver_operating_currents_differ_from_admission')
    require(set(row['configured_endpoints']) == set(row['configured_currents']), 'complete_solver_endpoints_required')
    # Both graph and solver must consume the identical native bank and branch
    # allocations. A hash on the graph alone cannot authorize edited weights.
    for net, endpoint in row['configured_endpoints'].items():
        require(net in row['declared_transport_graph']['nets'], 'unadmitted_solver_net')
        require(set(endpoint) == {'refs_src', 'refs_sink', 'src_branches_A', 'sink_branches_A'},
            'exact_solver_endpoint_selector_schema_required')
        for side, direction in (('src', 'sources'), ('sink', 'sinks')):
            ids = row['declared_transport_graph']['nets'][net][direction]
            branches = endpoint[side + '_branches_A']
            require(len(branches) == len(ids), 'solver_branch_inventory_changed')
            for terminal, branch in zip(ids, branches):
                require(set(branch) <= {'refs', 'amps', 'pad_uuids', 'layers'},
                    'exact_solver_branch_selector_schema_required')
                require(branch['refs'] == row['native_terminal_binding'][terminal]['refs']
                    and branch['amps'] == scenario['terminal_currents_A'][terminal],
                    'solver_branch_allocation_changed')
                if 'pad_uuids' in branch:
                    require(sorted(branch['pad_uuids']) == row['native_terminal_binding'][terminal]['pad_uuids'],
                        'solver_native_pad_selection_changed')
                require(branch.get('layers') == row['native_terminal_binding'][terminal].get('layers'),
                    'solver_native_layer_selection_changed')
            require(set(endpoint['refs_' + side]) == {ref for branch in branches for ref in branch['refs']},
                'solver_endpoint_bank_changed')
    row.update(condition)
    row['transport_admission'] = admission
    row['confirmation_binding'] = confirmation_binding(admission, mode, confirmation_index)
    row['required_operating_scenarios'] = required
    row['confirmations_per_scenario'] = 2
    row['expected_confirmation_count'] = 2 * len(required)
    row.pop('operating_input_sha256', None)
    row['operating_input_sha256'] = digest(row)
    return row


def confirmation_matrix(path, reports, *, board_hint, operating_plan):
    """Receive every required mode twice, never silently just the default mode."""
    from .completed_requirements import thermal_join
    declaration = json.loads(Path(operating_plan).read_text())
    modes = declaration.get('required_operating_scenarios') or []
    expected = 2 * len(modes)
    result = dict(schema=1, ok=False, complete=False, errors=[], required_operating_scenarios=modes,
        confirmations_per_scenario=2, expected_confirmation_count=expected,
        observed_confirmation_count=len(reports), production_temperature_qualified=False, release_authority=False)
    try:
        require(bool(modes) and declaration.get('expected_confirmation_count') == expected
            and declaration.get('confirmations_per_scenario') == 2 and len(reports) == expected,
            'two_by_N_complete_operating_confirmation_matrix_required')
        pairs = {mode: {} for mode in modes}
        for report in reports:
            screen = report.get('screening') or {}
            mode, index = screen.get('operating_scenario_id'), screen.get('confirmation_index')
            require(mode in pairs and type(index) is int and index in (0, 1) and index not in pairs[mode],
                'unique_operating_scenario_and_confirmation_required')
            supplied = (report.get('inputs') or {}).get('operating_plan') or {}
            require(all(supplied.get(k) == v for k, v in condition_identity(operating_plan, mode, index).items()),
                'exact_mode_and_confirmation_source_binding_required')
            pairs[mode][index] = report
        result['operating_results'] = {mode: thermal_join(path, [pair[0], pair[1]], board_hint=board_hint)
            for mode, pair in pairs.items()}
        result['complete'] = all(row.get('complete') is True for row in result['operating_results'].values())
        result['ok'] = all(row.get('ok') is True for row in result['operating_results'].values())
        result['production_temperature_qualified'] = result['ok']
    except Exception as exc:
        result['errors'].append(type(exc).__name__ + ':' + str(exc))
    return result


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--board', required=True)
    parser.add_argument('--board-hint', required=True)
    parser.add_argument('--operating-plan', required=True)
    parser.add_argument('--mode', required=True)
    parser.add_argument('--confirmation-index', type=int, default=0)
    parser.add_argument('--screen', action='store_true')
    parser.add_argument('--continuation-dir')
    parser.add_argument('--output', required=True)
    args = parser.parse_args(argv)
    from .completed_requirements import thermal_screen, thermal_inputs
    kwargs = dict(board_hint=args.board_hint, operating_plan=args.operating_plan,
        operating_scenario_id=args.mode, confirmation_index=args.confirmation_index)
    result = thermal_screen(args.board, continuation_dir=args.continuation_dir, **kwargs) if args.screen else thermal_inputs(args.board, **kwargs)
    Path(args.output).write_text(json.dumps(result, sort_keys=True, indent=2) + '\n')
    print(json.dumps(dict(output=args.output, complete=result.get('complete'), screening_usable=result.get('screening_usable'),
        errors=result.get('errors'), pending=result.get('pending'), progress=result.get('continuation_progress'))))


if __name__ == '__main__':
    main()
