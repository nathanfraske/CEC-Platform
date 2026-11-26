"""Read-only, source-bound assembled Kelvin topology for one real input leg.

The legacy copper-only receipt is retained unchanged beside the conditional
assembled receipt. Registered fitted components do not supply PCB copper,
joint/current/thermal ratings, installed geometry or release authority.
Run bounded legs independently; a successful leg is not a whole-board pass.
"""
import argparse
import hashlib
import json
import math
from pathlib import Path
import time

import pcbnew

import cec_assembled_component_links as components
import cec_force_current as force
import cec_force_sense_evidence as sense
import cec_kelvin_copper_cut as cut


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def replay_leg(source, *, board_hint, schematic, selections, input_ref, leg, timeout_s=9.):
    """Resolve authority afresh; never consume a caller's success/terminal list."""
    if (type(timeout_s) not in (int,float) or not math.isfinite(timeout_s)
            or not 0 < timeout_s <= 9. or type(input_ref) is not str
            or not input_ref or leg not in ('p','n')):
        raise ValueError('bounded_exact_assembled_input_leg_required')
    source = Path(source).resolve(strict=True)
    start = time.monotonic()
    deadline = start+timeout_s
    before, code_before = force._family(source, board_hint), force._code_identity()
    result = dict(schema=1, operation='assembled_force_sense_leg_topology',
        scope='one_declared_input_leg_with_registered_fitted_component_connections',
        source=str(source), board_hint=str(board_hint), source_sha256=components._sha(source),
        input_ref=input_ref, leg=leg, complete=False, conditional_topology_ok=None,
        changed=False, full_kelvin_qualification=False, electrical_rating_qualified=False,
        release_authority=False, errors=[])
    try:
        board = pcbnew.LoadBoard(str(source))
        context = components.bind(board, selections, schematic,
            timeout_s=min(7., max(.001, deadline-time.monotonic())))
        native = sense.audit(board, board_hint=board_hint, deadline=deadline,
            _shard=('leg',input_ref,leg))
        result['copper_only_leg_evidence'] = native
        if (native.get('stop') or not native.get('shard_complete')
                or native.get('lineage',{}).get('ok') is not True):
            raise ValueError('complete_fresh_input_lineage_required')
        selected = [row for row in native['shard_inventory']['legs']
            if (row['input_ref'],row['leg']) == (input_ref,leg)]
        if len(selected) != 1:
            raise ValueError('unique_fresh_input_leg_required')
        row = selected[0]
        if native.get('authority',{}).get(row['net'],{}).get('complete') is not True:
            raise ValueError('complete_fresh_current_terminal_authority_required')
        # Exact full terminal identities, not ref/pad-number equivalence.
        pads = {}
        for fp in board.GetFootprints():
            for pad in fp.Pads():
                key = json.dumps(sense._pad_identity(pad), sort_keys=True)
                if key in pads:
                    raise ValueError('ambiguous_native_terminal_identity')
                pads[key] = pad
        def terminal(identity):
            return pads[json.dumps(identity, sort_keys=True)]
        assembled = cut.audit(board, terminal(row['source_pad']),
            terminal(row['sense_terminal']),
            [terminal(item) for item in row['authority_excluding_cut']],
            deadline=deadline, _component_context=context)
        result['assembled_topology'] = assembled
        result['conditional_topology_ok'] = assembled['ok']
        result['complete'] = assembled['complete']
        result['enrollment_source_files'] = dict(context._files)
    except Exception as exc:
        result.update(complete=False, conditional_topology_ok=None)
        result['errors'].append(dict(type=type(exc).__name__, detail=str(exc)))
    finally:
        after, code_after = force._family(source, board_hint), force._code_identity()
        result['source_family'] = before
        result['source_family_after_sha256'] = _digest(after)
        result['code_identity_before_sha256'] = _digest(code_before)
        result['code_identity_after_sha256'] = _digest(code_after)
        result['source_unchanged'] = before == after
        result['code_unchanged'] = code_before == code_after
        result['identity_stable'] = result['source_unchanged'] and result['code_unchanged']
        if not result['identity_stable']:
            result.update(complete=False, conditional_topology_ok=None)
            result['errors'].append(dict(type='IdentityFailure', detail='source_family_or_code_changed'))
        result['elapsed_s'] = round(time.monotonic()-start,6)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--board', required=True)
    parser.add_argument('--board-hint', required=True)
    parser.add_argument('--schematic', required=True)
    parser.add_argument('--selections', required=True, help='JSON list of exact footprint UUID/model IDs')
    parser.add_argument('--input-ref', required=True)
    parser.add_argument('--leg', required=True, choices=('p','n'))
    parser.add_argument('--timeout-s', type=float, default=9.)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    selection_path = Path(args.selections)
    if selection_path.stat().st_size > 16384:
        parser.error('selection file exceeds 16 KiB')
    protected = force._protected_paths(Path(args.board).resolve(strict=True), args.board_hint)
    protected.update(str(path) for path in components.metadata._hierarchy(
        Path(args.schematic), deadline=time.monotonic()+2.))
    protected.update(str((components.ROOT/model['pdf']).resolve())
        for model in components.MODELS.values())
    protected.add(str(selection_path.resolve(strict=True)))
    force._check_output(args.output, protected)
    selection_sha = components._sha(selection_path)
    result = replay_leg(args.board, board_hint=args.board_hint, schematic=args.schematic,
        selections=json.loads(selection_path.read_text()), input_ref=args.input_ref,
        leg=args.leg, timeout_s=args.timeout_s)
    if selection_sha != components._sha(selection_path):
        raise ValueError('component_selection_file_changed')
    force._check_output(args.output, protected)
    Path(args.output).write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps({key:result[key] for key in ('input_ref','leg','complete',
        'conditional_topology_ok','identity_stable','elapsed_s','errors')}))
    return 0 if result['complete'] and result['conditional_topology_ok'] is True else 2


if __name__ == '__main__':
    raise SystemExit(main())
