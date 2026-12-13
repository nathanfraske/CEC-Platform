"""Finite completed-board functional checks and explicit thermal evidence gaps.

Call each observe()/thermal_screen() in its own externally <=10s process.
The coordinator receives the exact finite checker denominator. Native DRC,
fill, actual rated copper, returns, pairs and assembly have separate receivers.
No old nominal pour location or expected synthesized contour is a requirement.
"""
from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
import math
import time

from .identity import observation_code_identity, digest, require


CHECKER_IDS = (
    "kelvin-sense-fcu-no-via", "kelvin-sense-adjacent-shunt",
    "kelvin-sense-from-inner-pad", "kelvin-sense-no-connector-tap",
    "high-current-stackup-2oz", "hub-stackup-6layer", "through-vias-only",
    "netclass-geometry-conformance", "via-on-pad", "ic-power-ground-connected",
    "buck-switch-cell-placement", "decoupling-cap-owner", "hot-sensitive-separation",
)
PLACEMENT = frozenset(("kelvin-sense-adjacent-shunt", "buck-switch-cell-placement",
                       "decoupling-cap-owner", "hot-sensitive-separation"))
FAB = frozenset(("high-current-stackup-2oz", "hub-stackup-6layer", "through-vias-only"))
NOT_APPLICABLE = {
    "kelvin-sense-fcu-no-via": {"no INA sense-input nets resolved"},
    "kelvin-sense-adjacent-shunt": {"no sense IC / shunt pair to check"},
    "kelvin-sense-from-inner-pad": {"no shunt / sense nets"},
    "kelvin-sense-no-connector-tap": {"no 2-pad shunt / sense nets"},
    "high-current-stackup-2oz": {"not an approved high-current board family"},
    "hub-stackup-6layer": {"not a Hub board"},
    "via-on-pad": {"no vias on this board (floorplan or fully-planar route)"},
    "buck-switch-cell-placement": {"no fitted TLV62569"},
    "decoupling-cap-owner": {"no audited powered devices resolved"},
    "hot-sensitive-separation": {"no hot/sensitive pair to separate on this board"},
}


def plan():
    """One checker per fresh native process, then a non-native exact join."""
    return dict(schema=1, source=list(CHECKER_IDS), candidate=list(CHECKER_IDS),
                native_timeout_s=8.0, external_process_timeout_s=9.5,
                full_exact_denominator=True, release_authority=False)


def _scope(path, checker_id):
    import cec_additive_route_receiving as native
    import cec_force_current as force

    root, nodes = native._nodes(path)
    if checker_id in PLACEMENT:
        material = [node for node in nodes.values() if node[0] == "footprint"]
        kind = "all_native_footprints_including_values_pads_and_poses"
    elif checker_id in FAB:
        ids = {id(node) for node in nodes.values()}
        material = [node for node in root if id(node) not in ids]
        material.extend(node for node in nodes.values() if node[0] == "via")
        kind = "literal_board_stack_settings_and_every_native_via"
    elif checker_id == "via-on-pad":
        material = [node for node in nodes.values() if node[0] in ("footprint", "via")]
        kind = "every_native_pad_footprint_and_via"
    else:
        # Electrical topology / neckdowns can depend on any saved copper.
        # Until a narrower complete dependency inventory exists, no opaque
        # failure is inherited across a changed electrical input scope.
        material = root
        kind = "entire_native_electrical_material_and_settings"
    return dict(kind=kind, sha256=digest(dict(native=material,
                                              companion_files=force._sidecars(path))))


def _netclass_feature_scope(board,path,payload):
    """Every independently reported bad feature, with exact native geometry.

    A fresh candidate checker still proves the classification at its current
    location. A remaining deficit can be inherited only for the same literal
    failed primitive and unchanged rule authority, never by counts/categories.
    """
    import cec_additive_route_receiving as native
    import cec_force_current as force
    root,nodes=native._nodes(path)
    items={str(item.m_Uuid.AsString()):item for item in board.GetTracks()}
    require(type(payload)is list and 0<len(payload)<=16384,
            'complete_netclass_failed_feature_payload_required')
    features={}
    for row in payload:
        require(type(row)is dict and row.get('kind')in('track','via_dia','via_drill')
                and type(row.get('net'))is str and type(row.get('class'))is str
                and type(row.get('uuids'))is list and type(row.get('count'))is int
                and row['count']==len(row['uuids'])>0,
                'exact_netclass_failed_feature_denominator_required')
        for key in row['uuids']:
            require(type(key)is str and key in items and key in nodes
                    and str(items[key].GetNetname())==row['net']
                    and nodes[key][0]in(('segment','arc')if row['kind']=='track'else('via',)),
                    'netclass_failure_requires_actual_native_feature')
            identity=(row['net'],row['class'],row['kind'],key)
            require(identity not in features,'duplicate_netclass_failed_feature_identity')
            features[identity]=dict(net=row['net'],netclass=row['class'],kind=row['kind'],
                uuid=key,native_primitive_sha256=digest(nodes[key]))
    owned={id(node)for node in nodes.values()}
    return dict(kind='complete_actual_netclass_failed_features',
        authority_sha256=digest(dict(settings=[node for node in root if id(node)not in owned],
            companions=force._sidecars(path))),
        features=[features[key]for key in sorted(features)],
        every_fresh_candidate_finding_enumerated=True)


def _unchanged_netclass_debt(before,after):
    a,b=before['dependency_scope'],after['dependency_scope']
    if (a.get('kind')!='complete_actual_netclass_failed_features'
            or b.get('kind')!=a['kind']or not a.get('authority_sha256')
            or a['authority_sha256']!=b.get('authority_sha256')
            or a.get('every_fresh_candidate_finding_enumerated')is not True
            or b.get('every_fresh_candidate_finding_enumerated')is not True):return False
    def inventory(scope,report):
        rows=scope.get('features')
        require(type(rows)is list and rows,'literal_netclass_failed_feature_scope_required')
        identities=[(row['net'],row['netclass'],row['kind'],row['uuid'])for row in rows]
        require(len(set(identities))==len(rows),'unique_netclass_failed_feature_scope_required')
        payload=report['verdict']['payload'];expected=[]
        require(type(payload)is list and payload,'complete_netclass_failed_feature_payload_required')
        for row in payload:
            require(type(row)is dict and type(row.get('uuids'))is list
                    and type(row.get('count'))is int and row['count']==len(row['uuids'])>0,
                    'exact_netclass_failed_feature_denominator_required')
            expected.extend((row['net'],row['class'],row['kind'],key)for key in row['uuids'])
        require(len(set(expected))==len(expected)and set(expected)==set(identities),
                'netclass_scope_must_cover_every_actual_finding')
        return {key:row['native_primitive_sha256']for key,row in zip(identities,rows)}
    old,new=inventory(a,before),inventory(b,after)
    return all(old.get(key)==value for key,value in new.items())


def _via_failure_identity(row):
    require(type(row)is dict and row.get('type')=='via_on_pad'
            and row.get('kind')in('via_in_pad_same_net','short_diff_net')
            and all(type(row.get(key))is str and row[key] for key in
                    ('via_uuid','pad_uuid','footprint_uuid')),
            'actual_via_pad_failed_pair_identity_required')
    return (row['kind'],row['via_uuid'],row['pad_uuid'],row['footprint_uuid'])


def _via_feature_scope(board,path,payload):
    """Bind the complete fresh overlap denominator to literal failed pairs.

    The checker caps only its human-readable examples, never its payload.
    Re-enumerate its uncapped native overlap lists here so a missing payload
    row cannot become purportedly complete inherited manufacturing debt.
    """
    import cec_native_construction_frame as frame
    import cec_constraints as constraints
    import cec_force_current as force
    require(type(payload)is list and 0<len(payload)<=16384,
            'complete_via_pad_failed_pair_payload_required')
    same,different,_=constraints._via_pad_overlaps(board)
    expected=[dict(type='via_on_pad',kind=kind,**row)
              for kind,rows in (('via_in_pad_same_net',same),('short_diff_net',different))
              for row in rows]
    def inventory(rows):
        result={}
        for row in rows:
            key=_via_failure_identity(row)
            require(key not in result,'duplicate_via_pad_failed_pair_identity')
            result[key]=row
        return result
    actual,reported=inventory(expected),inventory(payload)
    require(actual==reported,'via_pad_payload_must_cover_every_actual_finding')
    # Canonical native serialization receives geometry, not inconsequential
    # numeric spelling/formatting differences between saved board writers.
    root,nodes=frame.nodes(board,time.monotonic()+8.)
    vias={str(item.m_Uuid.AsString()):item for item in board.GetTracks()
          if item.GetClass()=='PCB_VIA'}
    pads={str(pad.m_Uuid.AsString()):pad for fp in board.GetFootprints()for pad in fp.Pads()}
    features=[]
    for key,row in sorted(reported.items()):
        kind,via_uid,pad_uid,fp_uid=key
        require(via_uid in vias and pad_uid in pads and via_uid in nodes
                and fp_uid in nodes and nodes[via_uid][0]=='via'
                and nodes[fp_uid][0]=='footprint',
                'via_pad_failure_requires_actual_native_pair')
        pad=pads[pad_uid];fp=pad.GetParentFootprint()
        require(str(fp.m_Uuid.AsString())==fp_uid and str(fp.GetReference())==row['ref']
                and str(pad.GetNumber())==row['pad']
                and str(pad.GetNetname())==row['pad_net']
                and str(vias[via_uid].GetNetname())==row['via_net'],
                'via_pad_failure_native_terminal_identity_changed')
        # The whole containing footprint binds its absolute pose, every local
        # pad definition and fabrication overrides, not rounded report coords.
        features.append(dict(kind=kind,via_uuid=via_uid,pad_uuid=pad_uid,
            footprint_uuid=fp_uid,native_pair_sha256=digest(dict(
                via=nodes[via_uid],footprint=nodes[fp_uid]))))
    owned={id(node)for node in nodes.values()}
    return dict(kind='complete_actual_via_pad_failed_pairs',
        authority_sha256=digest(dict(settings=[node for node in root if id(node)not in owned],
            companions=force._sidecars(path))),features=features,
        every_fresh_candidate_finding_enumerated=True)


def _unchanged_via_debt(before,after):
    a,b=before['dependency_scope'],after['dependency_scope']
    if (a.get('kind')!='complete_actual_via_pad_failed_pairs'
            or b.get('kind')!=a['kind']or not a.get('authority_sha256')
            or a['authority_sha256']!=b.get('authority_sha256')
            or a.get('every_fresh_candidate_finding_enumerated')is not True
            or b.get('every_fresh_candidate_finding_enumerated')is not True):return False
    def inventory(scope,report):
        rows=scope.get('features');payload=report['verdict']['payload']
        require(type(rows)is list and rows and type(payload)is list and payload,
                'complete_via_pad_failed_pair_scope_required')
        pairs={}
        for row in rows:
            key=(row['kind'],row['via_uuid'],row['pad_uuid'],row['footprint_uuid'])
            require(key not in pairs and type(row.get('native_pair_sha256'))is str
                    and row['native_pair_sha256'],'unique_via_pad_failed_pair_scope_required')
            pairs[key]=row['native_pair_sha256']
        expected=[_via_failure_identity(row)for row in payload]
        require(len(set(expected))==len(expected)and set(expected)==set(pairs),
                'via_pad_scope_must_cover_every_actual_finding')
        return pairs
    old,new=inventory(a,before),inventory(b,after)
    return all(old.get(key)==value for key,value in new.items())


def observe(path, checker_id, *, board_hint, timeout_s=8.0):
    """Observe exactly one retained genuine final checker, without nested workers."""
    import pcbnew
    import cec_swig_guard
    import cec_constraints as constraints
    import cec_force_current as force

    require(checker_id in CHECKER_IDS and type(timeout_s) in (int, float)
            and 0 < timeout_s <= 8.0, "finite_completed_requirement_request_required")
    started = time.monotonic()
    path = Path(path).resolve(strict=True)
    before, epoch = force._family(path, board_hint), observation_code_identity()
    cec_swig_guard.pin()
    result = dict(schema=1, ok=False, complete=False, checker_id=checker_id,
                  source=str(path), board_hint=board_hint, source_family=before,
                  observer_code_identity=epoch, measurement_is_qualification=False,
                  release_authority=False, errors=[])
    try:
        registry = [row for row in constraints.REGISTRY if row.id == checker_id]
        require(len(registry) == 1 and not registry[0].superseded_by,
                "active_exact_completed_requirement_authority_required")
        declaration = registry[0]
        fn = constraints.CHECKERS.get(declaration.checker or checker_id)
        require(callable(fn), "completed_requirement_native_checker_missing")
        board = pcbnew.LoadBoard(str(path))
        with force._thermal_hint(board_hint):
            raw = fn(board, str(path), {})
        require(type(raw) in (tuple, list) and len(raw) in (2, 3)
                and (raw[0] is None or type(raw[0]) is bool) and type(raw[1]) is str,
                "literal_completed_requirement_measurement_required")
        result.update(rule=asdict(declaration),
            resolved_parameters={key: constraints._param(checker_id, key, value)
                                 for key, value in declaration.params.items()},
            dependency_scope=_scope(path, checker_id),
            verdict=dict(ok=raw[0], detail=raw[1], payload=raw[2] if len(raw) == 3 else None))
        if checker_id=='netclass-geometry-conformance'and raw[0]is False:
            result['dependency_scope']=_netclass_feature_scope(board,path,result['verdict']['payload'])
        if checker_id=='via-on-pad'and raw[0]is False:
            result['dependency_scope']=_via_feature_scope(board,path,result['verdict']['payload'])
        require(before == force._family(path, board_hint) and epoch == observation_code_identity(),
                "completed_requirement_source_or_observer_changed")
        require(time.monotonic() - started <= timeout_s,
                "completed_requirement_observation_deadline")
        result.update(ok=True, complete=True)
    except Exception as exc:
        result["errors"].append(type(exc).__name__ + ":" + str(exc))
    result["elapsed_s"] = time.monotonic() - started
    return result


def receive(source, candidate, before, after, *, board_hint):
    """Receive exact observations; unchanged input scopes may retain real debt."""
    import cec_force_current as force

    result = dict(schema=1, ok=False, complete=False, scope="completed_native_functional_requirements",
                  passed=[], not_applicable=[], inherited_debt=[], blockers=[], errors=[],
                  inherited_debt_qualified=False, release_authority=False)
    try:
        require(type(before) is list and type(after) is list,
                "complete_native_requirement_observation_lists_required")
        epoch = observation_code_identity()
        pairs = []
        for path, reports in ((source, before), (candidate, after)):
            family = force._family(path, board_hint)
            mapping = {row["checker_id"]: row for row in reports}
            require(len(mapping) == len(reports) == len(CHECKER_IDS)
                    and set(mapping) == set(CHECKER_IDS),
                    "exact_full_completed_requirement_denominator_required")
            for cid, row in mapping.items():
                require(row.get("schema") == 1 and row.get("ok") is True
                        and row.get("complete") is True and not row.get("errors")
                        and row.get("source") == str(Path(path).resolve())
                        and row.get("board_hint") == board_hint
                        and row.get("source_family") == family
                        and row.get("observer_code_identity") == epoch
                        and type(row.get("elapsed_s")) in (int, float) and 0 <= row["elapsed_s"] <= 8.0,
                        "complete_current_identity_bound_requirement_observation_required:" + cid)
            pairs.append(mapping)
        old, new = pairs
        for cid in CHECKER_IDS:
            a, b = old[cid], new[cid]
            require(digest(a["rule"]) == digest(b["rule"])
                    and digest(a["resolved_parameters"]) == digest(b["resolved_parameters"]),
                    "completed_requirement_rule_or_threshold_changed:" + cid)
            verdict = b["verdict"]
            if verdict["ok"] is True:
                result["passed"].append(cid)
            elif verdict["ok"] is None and verdict["detail"] in NOT_APPLICABLE.get(cid, set()):
                result["not_applicable"].append(dict(checker_id=cid, reason=verdict["detail"]))
            elif (cid=='netclass-geometry-conformance'and verdict['ok']is False
                    and a['verdict']['ok']is False and _unchanged_netclass_debt(a,b)):
                result['inherited_debt'].append(dict(checker_id=cid,verdict=verdict,
                    exact_unchanged_failed_native_features=b['dependency_scope'],qualified=False))
            elif (cid=='via-on-pad'and verdict['ok']is False
                    and a['verdict']['ok']is False and _unchanged_via_debt(a,b)):
                result['inherited_debt'].append(dict(checker_id=cid,verdict=verdict,
                    exact_unchanged_failed_native_features=b['dependency_scope'],qualified=False))
            elif verdict["ok"] is False and a["verdict"]["ok"] is False and (
                digest(a["verdict"]) == digest(verdict)
                and digest(a["dependency_scope"]) == digest(b["dependency_scope"])):
                result["inherited_debt"].append(dict(checker_id=cid, verdict=verdict,
                    exact_unchanged_dependency_scope=b["dependency_scope"], qualified=False))
            else:
                result["blockers"].append(dict(checker_id=cid, verdict=verdict,
                    reason="failed_or_unknown_changed_native_requirement"))
        result.update(complete=True, ok=not result["blockers"])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        result["errors"].append(str(exc))
    return result


def thermal_inputs(path, *, board_hint, operating_plan=None, operating_scenario_id=None, confirmation_index=0):
    """Name missing physical facts, rather than treating a false flag as policy."""
    import cec_board_policy as policy
    import cec_thermal_contract as contract
    import cec_thermal_overlay as overlay

    currents, stackup, endpoints, historical_cooling = overlay.board_thermal_config(
        str(path), board_hint=board_hint)
    operating = None
    if operating_plan is not None:
        from .thermal_operating_sources import operating_inputs
        operating = operating_inputs(path, operating_plan=operating_plan,
            mode=operating_scenario_id, confirmation_index=confirmation_index)
        currents, stackup, endpoints, historical_cooling = (operating[key] for key in (
            'configured_currents', 'configured_stackup', 'configured_endpoints', 'historical_cooling'))
    heat = contract.from_board(str(path), board_hint=board_hint,
                              transport_currents=currents, transport_endpoints=endpoints)
    if operating:
        for ref, watts in operating['component_heat_overrides_W'].items():
            require(ref in heat['component_power_W'], 'operating_heat_source_identity_required')
            heat['component_power_W'][ref] = watts
            for row in heat['sources']:
                if row['ref'] == ref:
                    row.update(watts=watts, unverified=True,
                        operating_basis='source-authorized conservative current bound, not typical duty')
            heat['unverified_refs'] = sorted(set(heat['unverified_refs']) | {ref})
    declaration = policy.load(path, board_hint=board_hint)
    params = declaration.get("params") or {}
    missing = []
    if operating and operating['missing_allocations']:
        missing.append(dict(kind='full_board_operating_current_coverage',
            missing_allocations=operating['missing_allocations'],
            positive_transport_only=True, current_coverage_complete=False))
    if not heat.get("mapping_ok"):
        missing.append(dict(kind="source_artifact_heat_mapping", issues=heat.get("mapping_issues")))
    if heat.get("unverified_refs"):
        missing.append(dict(kind="verified_worst_case_component_heat", refs=heat["unverified_refs"],
            sources=[row for row in heat.get("sources", []) if row.get("unverified")]))
    if heat.get("uncovered_active_refs"):
        missing.append(dict(kind="active_component_heat_coverage", refs=heat["uncovered_active_refs"]))
    # The current model contains heat in W and source coordinates, but no
    # junction/package-to-local-board temperature model or verified margins.
    # Report those actual absent quantities per modeled active source.
    active = [row for row in heat.get("sources", []) if row["ref"].startswith(("U", "Q"))]
    if active:
        missing.append(dict(kind="board_to_package_temperature_margin",
            refs=sorted(row["ref"] for row in active),
            required_quantities=["selected_package_thermal_transfer_model", "component_temperature_limit",
                                 "installed_board_coupling_and_margin_basis"],
            available_source_quantities=sorted({key for row in active for key in row})))
    missing.append(dict(kind="installed_enclosure_boundary_evidence",
        available_policy_fields={key: value for key, value in params.items()
                                 if any(term in key for term in ("thermal", "stack_gap", "stack_inward"))},
        absent_from_executable_board_configuration=["installed_wall_or_air_boundary_temperature_basis",
            "enclosure_geometry_orientation_vent_or_channel_boundary_model",
            "validated_effective_heat_transfer_for_installed_configuration"],
        historical_case_conductance_is_qualification=False,
        no_additional_cooling_credit_used=True))
    return dict(schema=1, board_hint=board_hint, heat_contract=heat,
                operating_plan=operating,
                configured_currents=currents, configured_stackup=stackup,
                configured_endpoints=endpoints, historical_cooling=historical_cooling,
                missing_qualification_facts=missing,
                screening_usable=heat.get("mapping_ok") is True and bool(heat.get("component_power_W")),
                production_temperature_qualified=not missing, release_authority=False)


def _thermal_preparation_identity(path, board_hint, family, epoch, *, operating_condition=None):
    """Resolve the same semantic authority as jobs, including non-stem data."""
    import os
    import shutil
    import pcbnew
    import _pcbnew
    import cec_board_policy
    from . import authority
    from .identity import inspection
    from cec_native_library_context import authority as library_authority
    policy_path = cec_board_policy.policy_path(str(path), board_hint=board_hint)
    table = next((parent/'fp-lib-table' for parent in
        (Path(path).parent, Path(policy_path).parent if policy_path else Path(path).parent)
        if (parent/'fp-lib-table').is_file()), None)
    native_paths = [Path(pcbnew.__file__), Path(_pcbnew.__file__)]
    cli = shutil.which('kicad-cli')
    if cli:
        native_paths.append(Path(cli))
    # Deadline epochs and ledger paths control execution, not physical inputs.
    # Every other CEC/KiCad setting remains bound, including cooling/backend.
    transient = {'CEC_OPERATION_DEADLINE_EPOCH', 'CEC_JOB_DEADLINE_EPOCH',
                 'CEC_OPERATION_LEDGER', 'CEC_OPERATION_LEDGER_PATH',
                 'CEC_OPERATION_OWNER_PID', 'CEC_OPERATION_PROGRESS', 'CEC_OPERATION_STACKS'}
    environment = {key: value for key, value in authority.environment_identity().items()
                   if key not in transient}
    return dict(purpose='exact_completed_thermal_preparation', schema=1,
        source=str(path), source_family=family, observer_code_identity=epoch,
        authority_inputs=authority.inputs(path, board_hint), environment=environment,
        native_artifacts={str(p.resolve()): inspection.sha(p) for p in native_paths},
        library=library_authority(path, table) if table else None,
        recipe=dict(board_hint=board_hint, operating_condition=operating_condition, ambient_C=50., grid_mm=.4,
                    additional_h_W_m2K=0., case_cooling=False))


def thermal_screen(path, *, board_hint, timeout_s=8.0, topology_observation=None, continuation_dir=None,
                   operating_plan=None, operating_scenario_id=None, confirmation_index=0):
    """One bounded existing board-field solve; missing physical facts stay blocking.

    This is an observation for the finite two-solve confirmation plan. Each
    screening result retains the raw physical limitations. No guessed case
    conductance, fan coefficient or relaxed temperature threshold is supplied.
    """
    import cec_force_current as force
    import cec_thermal_overlay as overlay

    require(type(timeout_s) in (int, float) and 0 < timeout_s <= 8.0,
            "bounded_completed_thermal_screen_required")
    started = time.monotonic()
    path = Path(path).resolve(strict=True)
    family, epoch = force._family(path, board_hint), observation_code_identity()
    result = dict(schema=1, ok=False, complete=False, source=str(path), board_hint=board_hint,
                  source_family=family, observer_code_identity=epoch, errors=[],
                  production_temperature_qualified=False, release_authority=False)
    try:
        from .thermal_operating_sources import condition_identity
        operating_condition = condition_identity(operating_plan, operating_scenario_id, confirmation_index)
        preparation = None
        preparation_identity = None
        if continuation_dir is not None:
            from cec_thermal_continuation import Store, own_directory
            preparation_identity = _thermal_preparation_identity(path, board_hint, family, epoch,
                operating_condition=operating_condition)
            preparation = Store(own_directory(continuation_dir)/'preparation', preparation_identity)
        inputs = (preparation.state['inputs'] if preparation is not None and preparation.state is not None
                  else thermal_inputs(path, board_hint=board_hint,
                      operating_plan=operating_plan, operating_scenario_id=operating_scenario_id,
                      confirmation_index=confirmation_index))
        result["inputs"] = inputs
        if inputs["screening_usable"]:
            topology_receipt = None
            if topology_observation is not None:
                require(topology_observation.get("complete") is True
                        and topology_observation.get("source") == str(path)
                        and topology_observation.get("source_family") == family
                        and topology_observation.get("observer_code_identity") == epoch
                        and topology_observation.get("board_hint") == board_hint,
                        "exact_current_native_thermal_topology_observation_required")
                if operating_plan is not None:
                    require(topology_observation.get('operating_condition') ==
                        condition_identity(operating_plan, operating_scenario_id, 0),
                        'exact_mode_bound_thermal_topology_observation_required')
                topology_receipt = topology_observation["mesh_receipt"]
            remaining = timeout_s - (time.monotonic() - started) - 0.15
            require(remaining > 0.2, "completed_thermal_preflight_deadline")
            pitch = 0.4
            if confirmation_index == 1:
                # Rebuild a finer mesh from the same saved geometry. A receipt
                # for the first pitch cannot authorize a different graph.
                prior = (topology_receipt or {}).get("topology") or {}
                pitch = (prior.get("selected_pitch_mm") or pitch) / 2.
                topology_receipt = None
            solved, _, label = overlay._solve_thermal(str(path), board_hint=board_hint,
                ambient=50.0, grid_mm=pitch, time_budget_s=remaining,
                additional_h_W_m2K=0.0, case_cooling=False,
                raster_topology_receipt=topology_receipt, continuation_dir=continuation_dir,
                preparation_store=preparation, preparation_inputs=inputs)
            operation = overlay._thermal_operation_report(solved)
            if inputs.get('operating_plan'):
                operating = inputs['operating_plan']
                operation['full_board_current_coverage_complete'] = operating['full_board_operating_plan_admitted']
                operation['positive_transport_diagnostic_only'] = not operating['full_board_operating_plan_admitted']
                if not operating['full_board_operating_plan_admitted']:
                    operation['current_injection_complete'] = False
            meta = solved.meta
            require(meta.get("geometry_source") == overlay.THERMAL_GEOMETRY_SOURCE
                    and meta.get("source_geometry_sha256")
                    and meta.get("source_geometry_sha256") == meta.get("analysis_geometry_sha256"),
                    "completed_thermal_source_geometry_unproved")
            rise = float(solved.max_T) - float(solved.ambient)
            result["screening"] = dict(max_T_C=float(solved.max_T), rise_C=rise,
                operating_scenario_id=(inputs.get('operating_plan') or {}).get('operating_scenario_id'),
                confirmation_index=confirmation_index,
                ambient_C=float(solved.ambient), limits=dict(rise_C=30.0, temperature_C=105.0),
                board_field_within_limits=(0.05 < rise <= 30.0 and float(solved.max_T) <= 105.0),
                cooling=label, operation=operation, requested_currents=solved.nets_requested,
                dropped_nets=solved.nets_dropped, absent_nets=solved.nets_absent,
                geometry_source=meta["geometry_source"], source_geometry_sha256=meta["source_geometry_sha256"])
            from cec_thermal_validation import observe as observe_mesh
            result["screening"]["mesh_sample"] = observe_mesh(solved)
            result["screening"]["raster_topology"] = meta.get("raster_topology")
            require(operation["operation_complete"] and operation["current_injection_complete"]
                    and solved.nets_requested, "completed_thermal_incomplete_operation_or_injection")
        require(family == force._family(path, board_hint) and epoch == observation_code_identity(),
                "completed_thermal_source_or_observer_changed")
        require(preparation_identity is None or preparation_identity ==
                _thermal_preparation_identity(path, board_hint, family, epoch, operating_condition=operating_condition),
                "completed_thermal_preparation_authority_changed")
        require(time.monotonic() - started <= timeout_s, "completed_thermal_observation_deadline")
        result.update(complete=True, ok=inputs["production_temperature_qualified"])
        if not result["ok"]:
            result["errors"].append("installed_component_and_enclosure_temperature_evidence_missing")
    except Exception as exc:
        from cec_thermal_continuation import Yield
        if isinstance(exc, Yield):
            # Pending leaves carry only the bound progress receipt. The final
            # observation retains the complete named heat/package/enclosure
            # facts; repeating that inventory per numeric unit wastes storage.
            result.pop("inputs", None)
            if (family == force._family(path, board_hint) and epoch == observation_code_identity()
                    and (preparation_identity is None or preparation_identity ==
                         _thermal_preparation_identity(path, board_hint, family, epoch, operating_condition=operating_condition))
                    and time.monotonic()-started <= timeout_s):
                progress = dict(exc.progress)
                if preparation is not None and progress['phase'] != 'source_declared_native_and_heat_prepared':
                    numerical_limit = progress['finite_work_unit_limit']
                    require(numerical_limit+preparation.revision <= preparation.state['finite_work_unit_limit'],
                            'thermal_preparation_complete_numerical_plan_denominator_required')
                    progress.update(numerical_revision=progress['revision'], preparation_revision=preparation.revision,
                        revision=progress['revision']+preparation.revision,
                        finite_numerical_work_unit_limit=numerical_limit,
                        finite_work_unit_limit=preparation.state['finite_work_unit_limit'])
                result.update(pending=True, continuation_progress=progress,
                              numerical_progress_is_temperature_qualification=False)
            else:
                result["errors"].append("thermal_checkpoint_epoch_changed_or_leaf_deadline_exceeded")
        else:
            result["errors"].append(type(exc).__name__ + ":" + str(exc))
    result["elapsed_s"] = time.monotonic() - started
    return result


def thermal_topology(path, *, board_hint, timeout_s=8.0, operating_plan=None, operating_scenario_id=None):
    """One finite native topology leaf; no current/temperature solve is started."""
    import pcbnew
    import cec_force_current as force
    import cec_thermal_overlay as overlay
    import cec_thermal2d as thermal
    import cec_current_binding as binding
    import cec_thermal_raster_topology as topology

    require(type(timeout_s) in (int, float) and 0 < timeout_s <= 8.0,
            "bounded_completed_thermal_topology_required")
    started = time.monotonic()
    path = Path(path).resolve(strict=True)
    family, epoch = force._family(path, board_hint), observation_code_identity()
    result = dict(schema=1, ok=False, complete=False, source=str(path), board_hint=board_hint,
                  source_family=family, observer_code_identity=epoch, errors=[], release_authority=False)
    try:
        if operating_plan is not None:
            from .thermal_operating_sources import condition_identity
            # Raster topology can be reused by the two confirmations of the
            # SAME bound condition, never silently across operating modes.
            result['operating_condition'] = condition_identity(operating_plan, operating_scenario_id, 0)
        currents, stackup, endpoints, _ = overlay.board_thermal_config(str(path), board_hint=board_hint)
        if operating_plan is not None:
            from .thermal_operating_sources import operating_inputs
            operating = operating_inputs(path, operating_plan=operating_plan, mode=operating_scenario_id)
            currents, stackup, endpoints = (operating[key] for key in (
                'configured_currents', 'configured_stackup', 'configured_endpoints'))
        filled, geometry = overlay._prepare_filled(str(path), return_provenance=True)
        board = pcbnew.LoadBoard(filled)
        if currents is None:
            currents = overlay.default_currents(filled)
        if stackup is None:
            stackup = {"F.Cu": 1., "In1.Cu": .5, "In2.Cu": .5, "B.Cu": 1.}
        currents, endpoints, _ = binding.resolve(board, currents, endpoints)
        parameters = dict(currents=currents, overrides=endpoints, stackup=stackup, grid_mm=.4,
                          include_traces=True, area_injection=True, ideal_pad_faces=False)
        report = topology.select_grid(board, thermal, currents=currents, overrides=endpoints,
            stackup=stackup, grid_mm=.4, deadline=started+timeout_s)
        result.update(topology=report, geometry=geometry)
        require(report["complete"] is True, "completed_thermal_topology_unknown:" + str(report.get("refusal")))
        result["mesh_receipt"] = topology.make_receipt(board, report, parameters=parameters)
        require(family == force._family(path, board_hint) and epoch == observation_code_identity(),
                "completed_thermal_topology_source_or_observer_changed")
        require(time.monotonic()-started <= timeout_s, "completed_thermal_topology_deadline")
        result.update(ok=True, complete=True)
    except Exception as exc:
        result["errors"].append(type(exc).__name__ + ":" + str(exc))
    result["elapsed_s"] = time.monotonic()-started
    return result


def thermal_solve(path, topology_observation, *, board_hint, timeout_s=8.0, continuation_dir=None,
                  operating_plan=None, operating_scenario_id=None, confirmation_index=0):
    return thermal_screen(path, board_hint=board_hint, timeout_s=timeout_s,
                          topology_observation=topology_observation, continuation_dir=continuation_dir,
                          operating_plan=operating_plan, operating_scenario_id=operating_scenario_id,
                          confirmation_index=confirmation_index)


def thermal_join(path, reports, *, board_hint, operating_plan=None):
    """Receive two independent complete screens, retaining physical unknowns.

    The board-field design-screen outcome and production temperature authority
    remain separate facts. Missing source/package/enclosure data are named,
    never converted into a fabricated temperature margin by a status flag.
    """
    import cec_force_current as force

    if operating_plan is not None:
        from .thermal_operating_sources import confirmation_matrix
        return confirmation_matrix(path, reports, board_hint=board_hint, operating_plan=operating_plan)
    result = dict(schema=1, ok=False, complete=False, design_screen_ok=False,
                  scope="two_independent_existing_board_field_screens",
                  production_temperature_qualified=False, release_authority=False,
                  physical_qualification_gaps=[], errors=[])
    try:
        path = Path(path).resolve(strict=True)
        family, epoch = force._family(path, board_hint), observation_code_identity()
        require(type(reports) is list and len(reports) == 2,
                "two_independent_completed_thermal_solve_observations_required")
        rises, temperatures, signatures = [], [], []
        for report in reports:
            require(report.get("complete") is True and report.get("source") == str(path)
                    and report.get("source_family") == family and report.get("board_hint") == board_hint
                    and report.get("observer_code_identity") == epoch
                    and type(report.get("elapsed_s")) in (int, float) and 0 <= report["elapsed_s"] <= 8.0,
                    "completed_current_identity_bound_thermal_observation_required")
            screen = report["screening"]
            operation = screen["operation"]
            require(operation.get("operation_complete") is True
                    and operation.get("current_injection_complete") is True
                    and operation.get("native_terminals_verified") is True
                    and operation.get("outer_converged") is True
                    and operation.get("board_outline_used") is True
                    and (operation.get("energy_balance") or {}).get("balanced") is True
                    and operation.get("budget_exhausted") is False
                    and type(operation.get("thermal_iterations_completed")) is int
                    and operation["thermal_iterations_completed"] > 0
                    and screen.get("requested_currents") and not screen.get("dropped_nets")
                    and not screen.get("absent_nets")
                    and screen["geometry_source"] == "source-declared-copper-only:v1"
                    and screen.get("source_geometry_sha256")
                    and screen["limits"] == dict(rise_C=30.0, temperature_C=105.0)
                    and screen["ambient_C"] == 50.0,
                    "complete_unmodified_existing_thermal_screen_contract_required")
            values = (screen["rise_C"], screen["max_T_C"])
            require(all(type(value) in (int, float) and math.isfinite(value) for value in values),
                    "finite_thermal_temperatures_required")
            rises.append(float(values[0]))
            temperatures.append(float(values[1]))
            signatures.append(digest({key: screen[key] for key in
                ("geometry_source", "source_geometry_sha256", "requested_currents", "limits", "ambient_C")}))
            result["physical_qualification_gaps"].append(report["inputs"]["missing_qualification_facts"])
        require(signatures[0] == signatures[1], "independent_thermal_confirmation_scenario_changed")
        require(min(rises) > .05 and abs(rises[0]-rises[1]) <= max(2., .2*max(rises)),
                "thermal_confirmation_disagreement_or_zero_rise_mirage")
        result.update(complete=True, worst_rise_C=max(rises), worst_temperature_C=max(temperatures),
                      within_temperature_limits=max(rises) <= 30.0 and max(temperatures) <= 105.0)
        from cec_thermal_validation import compare
        samples = [row["screening"].get("mesh_sample") for row in reports]
        if all(samples):
            coarse, fine = sorted(samples, key=lambda s: -s["pitch_mm"])
            mesh_errors = compare(coarse, fine)
        else:
            mesh_errors = ["missing_mesh_evidence"]
        result["design_screen_ok"] = result["within_temperature_limits"] and not mesh_errors
        result["mesh_review_errors"] = mesh_errors
        result["mesh_confirmation_verified"] = not mesh_errors
        if mesh_errors:
            result["errors"].append("thermal_distinct_stable_mesh_confirmation_required")
        result["production_temperature_qualified"] = (
            result["design_screen_ok"] and not mesh_errors and not any(result["physical_qualification_gaps"]))
        result["ok"] = result["production_temperature_qualified"]
        if not result["within_temperature_limits"]:
            result["errors"].append("existing_thermal_temperature_limits_exceeded")
        if any(result["physical_qualification_gaps"]):
            result["errors"].append("source_package_or_installed_enclosure_temperature_evidence_missing")
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        result["errors"].append(str(exc))
    return result
