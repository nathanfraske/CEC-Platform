"""Four-artifact assembly nonregression for an explicitly matched repack.

This isolated receiver does NOT replace either board's existing gates. Native
Source policy selects the contract, not the caller's geometry or allowances.
The two new members are observed together, never against a stale policy peer.
All electrical/current/Kelvin/thermal/release qualifications remain separate.
Run as one separately killable sub-ten-second leaf; deadlines are cooperative.
"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from .identity import require


def _sha(path):
    path = Path(path)
    require(path.is_file() and path.stat().st_size <= 32 * 1024 * 1024,
            'paired_repack_bounded_existing_artifact_required:' + str(path))
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _policies(boards, contract, root):
    import cec_assembly_envelope as assembly
    bindings = {}
    policies = {}
    for role in ('carrier', 'cover'):
        rows = []
        for epoch in ('old', 'new'):
            props = {str(key): str(value) for key, value in
                     boards[epoch + '_' + role].GetProperties().asdict().items()}
            raw = props.get('CEC_ASSEMBLY_POLICY')
            require(raw, 'paired_repack_native_source_policy_missing:' + role)
            row = json.loads(str(raw))
            require(type(row) is dict and row.get('role') == role,
                    'paired_repack_native_source_role_mismatch:' + role)
            require((root / row['contract']).resolve() == contract,
                    'paired_repack_contract_not_native_source_authority:' + role)
            rows.append(row)
        require(rows[0] == rows[1], 'paired_repack_native_assembly_policy_changed:' + role)
        policies[role] = rows[0]
        dependencies = assembly.dependencies(rows[0], root)
        pair = json.loads(dependencies[1].read_text())
        peer_role = 'cover' if role == 'carrier' else 'carrier'
        require(_sha(dependencies[2]) == pair[peer_role]['sha256'],
                'paired_repack_declared_source_peer_hash_changed:' + role)
        # Legacy peer declarations retain their exact Source authority, but
        # neither old nor new observations substitutes that stale geometry.
        for path in dependencies:
            path = path.resolve(); bindings[str(path)] = _sha(path)
    return policies, bindings


def _observe(carrier, cover, contract):
    import pcbnew
    import cec_assembly_envelope as assembly
    from cec_stack_fit_screen import vertical_screen

    result, _ = assembly.evaluate_boards(carrier, cover, contract)
    result.update(applicable=True, authority_unchanged=True, source_unchanged=True)
    result['vertical'] = vertical_screen(**contract['vertical'])
    result['ok'] &= result['vertical']['ok']
    result['vent_reservations'] = []
    result['unknown_facing_vent_copper_fill'] = []
    result['native_footprint_reservations'] = {}
    for role, board in (('carrier', carrier), ('cover', cover)):
        vents = assembly.facing_vents(result, contract, role)
        if vents:
            result['unknown_facing_vent_copper_fill'].extend(dict(receiver=role,
                zone_uuid=str(zone.m_Uuid.AsString())) for zone in board.Zones()
                if not zone.GetIsRuleArea() and zone.IsOnLayer(pcbnew.F_Cu)
                and not (zone.IsFilled() and zone.HasFilledPolysForLayer(pcbnew.F_Cu)))
        result['vent_reservations'].extend(dict(row, receiver=role)
            for row in assembly.vent_reservations(board, vents))
        result['native_footprint_reservations'][role] = assembly.footprint_reservation_check(board)
    result['ok'] &= all(row['ok'] for row in result['vent_reservations'])
    result['ok'] &= not result['unknown_facing_vent_copper_fill']
    result['complete'] = (not result['missing'] and result['vertical'].get('complete') is True
                          and not result['unknown_facing_vent_copper_fill'])
    result.pop('cover_in_carrier', None)
    result['check_count'] = len(result.pop('checks', []))
    return result


def _faults(observation):
    from .safety import _assembly_faults
    require(not observation['unknown_facing_vent_copper_fill'],
            'paired_repack_facing_vent_native_copper_fill_unknown')
    require(observation.get('complete') is True and not observation.get('missing'),
            'paired_repack_missing_physical_dimensions_are_unknown')
    faults = _assembly_faults(observation)
    for role, result in observation['native_footprint_reservations'].items():
        for finding in result['findings']:
            key = ('native_no_footprint_rule', role, finding['footprint_uuid'], finding['reservation_uuid'])
            require(key not in faults, 'paired_repack_ambiguous_native_rule_finding')
            faults[key] = ()
    return faults


def assembly_pair_repack(old_carrier, old_cover, new_carrier, new_cover, contract, *,
                         root=None, board_hints=None, timeout_s=8.):
    """Receive matched poses against one unchanged native-declared contract.

    ``contract`` is a file selected by BOTH native Source policies, never a
    replacement dict of caller-supplied dimensions. All four board bytes,
    contract, native policies, legacy authority files and board companions
    are bound and checked again after observing the actual selected pairs.
    Historical job/policy epochs still need the caller's persisted transport
    binding; this function cannot reconstruct an earlier contract-file hash.
    """
    import math
    from shapely.errors import ShapelyError
    from . import bulk_receiving
    from cec_pipeline.legacy import ROOT
    import cec_force_current as force

    started = time.monotonic()
    result = dict(ok=False, complete=False, errors=[],
        scope='four_artifact_matched_pair_declared_assembly_nonregression',
        assembly_qualified=False, physical_package_qualification=False,
        electrical_current_qualification=False, kelvin_qualification=False,
        thermal_qualification=False, inherited_faults_qualified=False,
        per_board_completed_gates_still_required=True, existing_per_board_gate_waiver=False,
        historical_job_authority_binding_required=True, release_authority=False)
    try:
        require(type(timeout_s) in (int, float) and math.isfinite(timeout_s) and 0 < timeout_s <= 8.,
                'paired_repack_bounded_leaf_deadline_required')
        deadline = started + timeout_s

        def tick():
            require(time.monotonic() < deadline, 'paired_repack_leaf_deadline')

        root = Path(ROOT if root is None else root).resolve()
        contract_path = Path(contract).resolve()
        paths = dict(zip(('old_carrier', 'old_cover', 'new_carrier', 'new_cover'),
                         map(lambda path: Path(path).resolve(),
                             (old_carrier, old_cover, new_carrier, new_cover))))
        require(paths['old_carrier'] != paths['old_cover'] and paths['new_carrier'] != paths['new_cover'],
                'paired_repack_distinct_native_pair_members_required')
        hashes = {key: _sha(path) for key, path in paths.items()}
        contract_hash = _sha(contract_path)
        contract_data = json.loads(contract_path.read_text())
        mating = contract_data['mating_pairs']
        require(type(mating) is list and 1 <= len(mating) <= 256
                and all(type(pair) is list and len(pair) == 2
                        and all(type(ref) is str and ref for ref in pair) for pair in mating)
                and len({tuple(pair) for pair in mating}) == len(mating),
                'paired_repack_complete_source_mating_interface_authority_required')
        require(contract_data['gap_mm'] == contract_data['vertical']['gap'],
                'paired_repack_planar_vertical_gap_authority_disagrees')
        result['files'] = {key: dict(path=str(path), sha256=hashes[key]) for key, path in paths.items()}
        result['contract'] = dict(path=str(contract_path), sha256=contract_hash)
        boards = {}
        for role in ('carrier', 'cover'):
            tick()
            before, after = bulk_receiving._boards(paths['old_' + role], paths['new_' + role])
            for epoch, board in (('old', before), ('new', after)):
                fps = list(board.GetFootprints())
                require(len(fps) <= 4096 and len({str(fp.GetReference()) for fp in fps}) == len(fps),
                        'paired_repack_unique_complete_native_population_required')
                boards[epoch + '_' + role] = board
        policies, authority = _policies(boards, contract_path, root)
        result.update(native_source_policies=policies, declared_source_authority=authority,
                      source_policies_and_mating_z_tolerance_contract_preserved=True)
        companions = {key: force._sidecars(path) for key, path in paths.items()}
        result['board_companions'] = companions
        for row in contract_data.get('hardware', []):
            for role, ref in zip(('carrier', 'cover'), row['anchor_pair']):
                source_anchor = boards['old_' + role].FindFootprintByReference(ref)
                target_anchor = boards['new_' + role].FindFootprintByReference(ref)
                require(source_anchor is not None and target_anchor is not None
                        and tuple(source_anchor.GetPosition()) == tuple(target_anchor.GetPosition())
                        and source_anchor.GetOrientationDegrees() == target_anchor.GetOrientationDegrees()
                        and source_anchor.GetLayer() == target_anchor.GetLayer(),
                        'paired_repack_fixed_source_hardware_anchor_pose_changed:' + role + ':' + ref)
        result['native_definition_receivers'] = {}
        result['native_mechanical_receivers'] = {}
        for role in ('carrier', 'cover'):
            tick()
            source, candidate = paths['old_' + role], paths['new_' + role]
            require(companions['old_' + role] == companions['new_' + role],
                    'paired_repack_board_companion_or_rules_changed:' + role)
            result['native_definition_receivers'][role] = bulk_receiving.receive(source, candidate)
            tick()
            result['native_mechanical_receivers'][role] = bulk_receiving.bulk_mechanical(
                source, candidate, board_hint=(board_hints or {}).get(role, role))
        for epoch in ('old', 'new'):
            tick()
            result[epoch + '_pair'] = _observe(boards[epoch + '_carrier'], boards[epoch + '_cover'], contract_data)
        tick()
        require(hashes == {key: _sha(path) for key, path in paths.items()}
                and contract_hash == _sha(contract_path)
                and all(_sha(path) == sha for path, sha in authority.items())
                and companions == {key: force._sidecars(path) for key, path in paths.items()},
                'paired_repack_artifact_or_authority_changed_during_observation')
        old, new = [_faults(result[epoch + '_pair']) for epoch in ('old', 'new')]
        added = sorted(new.keys() - old.keys())
        worse = sorted(key for key in old.keys() & new.keys()
                       if len(old[key]) != len(new[key]) or any(b < a for a, b in zip(old[key], new[key])))
        definition = list(result['native_definition_receivers'].values())
        mechanical = list(result['native_mechanical_receivers'].values())
        complete = all(row.get('complete') is True for row in definition + mechanical)
        native_ok = all(row.get('ok') is True for row in definition + mechanical)
        result.update(complete=complete, ok=complete and native_ok and not added and not worse,
            new_faults=added, worsened_faults=worse, inherited_unqualified_faults=sorted(new.keys() & old.keys()),
            all_selected_artifacts_and_authority_unchanged=True,
            declared_envelope_screen_ok=result['new_pair']['ok'] is True,
            matched_new_members_observed_together=True, stale_peer_geometry_used=False)
        if not result['ok']:
            result['errors'].append('paired_repack_native_or_declared_assembly_nonregression_refused')
    except (ValueError, TypeError, KeyError, RuntimeError, OSError, ShapelyError) as exc:
        result.update(ok=False, complete=False)
        result['errors'].append(str(exc))
    result['elapsed_s'] = round(time.monotonic() - started, 6)
    return result
