"""Bounded worker dispatch to independent physical validators."""

from __future__ import annotations
import json, time
from pathlib import Path
from cec_pipeline.legacy import ROOT, bootstrap

bootstrap()
import cec_suite_inspection as inspection
from . import geometry as design

from .identity import require, code_identity, family
from .native import _native, native_world
from .construction import _construct


def worker(job_path, step, output):
    started=time.monotonic()
    job = json.loads(Path(job_path).read_text())
    source = Path(job["source"])
    candidate = Path(job["candidate"])
    require(
        inspection.sha(source) == job["source_sha256"]
        and family(source) == job["source_family"],
        "source_family_changed",
    )
    require(job["code_identity"] == code_identity(), "workbench_code_epoch_changed")
    result = None
    if step == "world":
        world = native_world(source, job["board"])
        result = dict(world=world, audit=design.audit(world))
        # Model gaps are observable intent data, not a reason to block an
        # unfinished geometry inspection or silently use signal widths.
        try:
            import cec_current_topology as topology
            pcbnew,_ = _native()
            native = pcbnew.LoadBoard(str(source))
            result['current_requirements'] = topology.declared_model_inventory(native,job['board'])
        except (ValueError,RuntimeError,TypeError,KeyError,ImportError) as exc:
            result['current_requirements'] = dict(complete=False,error=str(exc),
                current_qualification=False,construction_allowed=True,release_authority=False)
    elif step == "construct_frame":
        result = _construct(source, candidate, job["request"], job["board"])
    elif step in('construct_fill_1','construct_fill_2','construct_fill_3'):
        import os
        import cec_field_coupling as field
        from cec_native_frozen_zone_access import _zones
        from .bulk_receiving import _boards
        from . import fill_plan
        from .identity import digest
        _,board=_boards(source,candidate)
        before=digest(_zones(board))
        fill=fill_plan.compile(source,board,time.monotonic()+8.)
        after=digest(_zones(board));stable=before==after
        if not stable:
            temporary=candidate.with_name('.bulk-fresh-fill.kicad_pcb')
            try:
                field._save_field_snapshot(board,temporary)
                os.replace(temporary,candidate)
            finally:
                if temporary.exists():temporary.unlink()
        result=dict(ok=True,complete=True,fill=fill,exact_fresh_process_fill_stable=stable,
            saved_fill_before_sha256=before,saved_fill_after_sha256=after,
            independent_receiving_required=True,release_authority=False)
    elif step.startswith("native_"):
        import cec_native_drc_runner as native

        path = source if step == "native_source" else candidate
        report = Path(output).with_name(step + ".native.json")
        result = native.run(
            path,
            report,
            reporting_build=job["reporting_build"],
            footprint_table=job["footprint_table"],
            timeout_s=8.5,
        )
        if result["ok"] and result["complete"]:
            raw = json.loads(report.read_text())
            result["counts"] = dict(
                opens=len(raw["unconnected_items"]),
                errors=sum(v["severity"] == "error" for v in raw["violations"]),
                warnings=sum(v["severity"] == "warning" for v in raw["violations"]),
                exclusions=len(raw.get("excluded_violations", [])),
            )
    elif step == "transaction_delta":
        construction = json.loads(
            (Path(job_path).parent / "construct.json").read_text()
        )["result"]
        require(construction.get("transaction_kind")=="bulk_edit","completed_bulk_transaction_required")
        from .bulk_receiving import receive
        process_packet=None
        from . import local_vip,edits
        import cec_additive_route_receiving as literal
        scoped=edits.local_vip_request(job['request'])
        _,nodes=literal._nodes(candidate)
        scoped=[row for row in scoped if row['uuid']in nodes and nodes[row['uuid']][0]=='via']
        require(local_vip.rows(construction.get('local_pofv_vias',[]))==local_vip.rows(scoped),
                'local_vip_construction_receipt_must_equal_durable_request')
        if scoped:process_packet=local_vip.packet(source,candidate,scoped)
        result = receive(source, candidate,process_authority=process_packet)
    elif step in ("bulk_fill", "bulk_power_material", "bulk_partitions", "bulk_bypass", "bulk_returns", "bulk_mechanical"):
        from . import bulk_receiving
        result = getattr(bulk_receiving, step)(source, candidate, board_hint=job["board"])
    elif step.startswith(('requirements_source_','requirements_candidate_')):
        from .completed_requirements import observe
        prefix='requirements_source_'if step.startswith('requirements_source_')else'requirements_candidate_'
        result=observe(source if prefix=='requirements_source_'else candidate,
                       step[len(prefix):],board_hint=job['board'])
    elif step=='functional':
        from .completed_requirements import CHECKER_IDS,receive
        from .workbench import Workbench
        from .execution import run
        workbench=Workbench(Path(job_path).parent.parent)
        observations=[];transport=[]
        for side in('source','candidate'):
            rows=[]
            for checker_id in CHECKER_IDS:
                name='requirements_'+side+'_'+checker_id
                try:
                    receipt=run(workbench,job['token'],name)
                except Exception as exc:
                    # Cache/identity faults may precede the leaf launcher.
                    # They block this observation, but cannot hide any of the
                    # remaining independent checks of the frozen snapshot.
                    receipt=dict(complete=False,error=type(exc).__name__+':'+str(exc))
                rows.append(receipt.get('result',{}))
                transport.append(dict(side=side,checker_id=checker_id,
                    complete=receipt.get('complete')is True,
                    source_observation_reused=receipt.get('source_observation_reused',False),
                    error=receipt.get('error')))
            observations.append(rows)
        result=receive(source,candidate,*observations,board_hint=job['board'])
        result['native_observers']=transport
        result['every_finite_observer_attempted']=len(transport)==2*len(CHECKER_IDS)
    elif step=='thermal_topology':
        from .completed_requirements import thermal_topology
        result=thermal_topology(candidate,board_hint=job['board'])
    elif step.startswith('thermal_solve_'):
        from .completed_requirements import thermal_solve
        from .thermal_transport import MAX_WORK_UNITS
        parts=step.split('_')
        require(len(parts)==4 and parts[2]in('0','1')and len(parts[3])==4
                and parts[3].isdigit()and int(parts[3])<MAX_WORK_UNITS,
                'bounded_independent_thermal_leaf_required')
        topology=json.loads((Path(job_path).parent/'thermal_topology.json').read_text())
        require(topology.get('complete')is True,'completed_thermal_topology_leaf_required')
        result=thermal_solve(candidate,topology['result'],board_hint=job['board'],
            confirmation_index=int(parts[2]),
            continuation_dir=Path(job_path).parent/('thermal-numerical-'+parts[2]))
        if result.get('pending')is True:
            # The job already binds the full native family and observer tree.
            # Keep a compact scalar progress receipt for each distinct leaf.
            from .identity import digest
            result=dict(pending=True,complete=False,errors=result.get('errors',[]),
                continuation_progress=result['continuation_progress'],
                source_family_sha256=digest(result['source_family']),
                observer_code_identity_sha256=digest(result['observer_code_identity']),
                numerical_progress_is_temperature_qualification=False)
    elif step in ("bulk_current_source","bulk_current_candidate"):
        import pcbnew
        import cec_constraints as constraints
        import cec_force_current as force
        import cec_current_debt as current
        path=source if step.endswith('_source')else candidate
        before=force._family(path,job['board']);epoch=force._code_identity()
        with force._thermal_hint(job['board']):
            board=pcbnew.LoadBoard(str(path))
            measurement=constraints.CHECKERS['trace-width-high-current'](board,str(path),{})
        current._snapshot(measurement)  # Refuse partial/truncated debt inventories.
        require(before==force._family(path,job['board'])and epoch==force._code_identity(),
                'bulk_current_observation_family_or_validator_changed')
        result=dict(ok=True,complete=True,measurement=measurement,source=str(path),
                    source_family=before,observer_code_identity=epoch,measurement_is_qualification=False)
    elif step == "current_pair":
        import cec_current_debt as current
        import cec_force_current as force
        observations=[]
        for stage,path in(('bulk_current_source',source),('bulk_current_candidate',candidate)):
            row=json.loads((Path(job_path).parent/(stage+'.json')).read_text())
            require(row.get('complete')is True,'complete_independent_current_observation_required')
            proof=row['result']
            require(proof.get('ok')is True and proof.get('complete')is True
                    and proof['source']==str(path)and proof['source_family']==force._family(path,job['board'])
                    and proof['observer_code_identity']==force._code_identity(),
                    'current_observation_source_or_validator_epoch_changed')
            observations.append(proof['measurement'])
        result=current.evaluate(*observations)
        result.update(before_result=observations[0],after_result=observations[1],
                      independent_source_observation_reused=True,fresh_candidate_observation=True)
    elif step == "assembly_pair":
        from .safety import assembly_pair

        result = assembly_pair(source, candidate)
    elif step == "pair_integrity":
        from cec_pipeline.pairs import receive

        result = receive(source, candidate, timeout_s=8.0)
    elif step == "kelvin_pair":
        from .safety import kelvin_pair

        result = kelvin_pair(source, candidate, board_hint=job["board"],
                             evidence_dir=Path(output).with_name("kelvin-replay"),
                             source_cache=Path(job_path).parent.parent/'source-observations'/'kelvin')
    elif step.startswith("fields_"):
        pcbnew, quiet = _native()
        import cec_field_coupling as field

        path = source if step == "fields_source" else candidate
        board = pcbnew.LoadBoard(str(path))
        result = field.field_coupling_summary(
            str(path),
            board=board,
            board_hint=job["board"],
            _work=field._ProposalWork(
                time.monotonic() + 8.0, 16384, 1000000, 1000000, 16384
            ),
        )
        result["complete"] = True
        result["blocker_keys"] = sorted(field.blocker_keys(result))
        from cec_pipeline.fields import _native_geometry, inventory

        wanted = {
            uid
            for row in result["interactions"]
            for member in row.get("member_track_uuids", [[uid] for uid in row["track_uuids"]])
            for uid in member
        }
        result["track_geometry"] = _native_geometry(board, wanted)
        result["semantic_inventory"] = inventory(result)
    elif step.startswith("craft_"):
        pcbnew, quiet = _native()
        import cec_route_quality as quality

        path = source if step == "craft_source" else candidate
        board = pcbnew.LoadBoard(str(path))
        result = quality.analyze_board(board)
        from .craft import inventory

        result["semantic_inventory"] = inventory(result, board)
    else:
        raise ValueError("unknown_worker_step")
    require(
        inspection.sha(source) == job["source_sha256"]
        and family(source) == job["source_family"],
        "source_changed_during_tool",
    )
    require(job["code_identity"] == code_identity(), "code_changed_during_tool")
    inspection.write_json(
        output,
        dict(complete=True, result=result, candidate_sha256=inspection.sha(candidate),
             elapsed_s=round(time.monotonic()-started,6)),
    )
