"""Durable thermal validation; one independently bounded numerical leaf per call.

The controller owns only scalar progress and receipts. Native geometry and
numerical work stay in separate externally killable workers. A stopped client
or checklist resumes the next unperformed unit, with no identical failed retry.
"""
from __future__ import annotations

import fcntl
import json
import time
from pathlib import Path

from .identity import digest, inspection, require

MAX_WORK_UNITS = 4096
MAX_JOB_BYTES = 2*1024**3
MAX_PACK_BYTES = 520*1024**2  # typed arrays plus bounded metadata


def _write(path, value):
    temporary=path.with_suffix(path.suffix+'.tmp')
    inspection.write_json(temporary,value)
    temporary.replace(path)


def _job_bytes(directory):
    total=0;count=0
    for path in directory.rglob('*'):
        count+=1
        require(count<=32768,'thermal_job_file_inventory_bound')
        require(not path.is_symlink(),'thermal_job_file_alias_forbidden')
        if path.is_file():total+=path.stat().st_size
    return total


def _retire_completed_numeric_cache(directory,scenario):
    """Retire only owned derived arrays after their final receipt is committed."""
    root=directory/('thermal-numerical-'+str(scenario))
    require(root.resolve().parent==directory.resolve()and not root.is_symlink(),
            'exact_owned_thermal_cache_directory_required')
    children=(root/'preparation',root/'numeric-inputs')
    inventory=[]
    # Inspect the entire tree before removing any child. A foreign root file
    # or aliased child must leave every owned pack untouched too.
    for folder in(*children,root):
        if not folder.exists():continue
        require(folder.is_dir()and not folder.is_symlink()and(
            folder==root or folder.resolve().parent==root.resolve()),
            'exact_owned_thermal_cache_directory_required')
        rows=list(folder.iterdir())
        # A stopped cleanup can leave an empty directory after unlinking its
        # owner and before rmdir. Removing that exact empty directory needs no
        # file authority. Nonempty directories still require their owner.
        if not rows:
            inventory.append((folder,[]));continue
        owner=folder/'thermal-numerical-owner.json'
        require(owner.is_file()and not owner.is_symlink()and owner.stat().st_size<=4096 and json.loads(owner.read_text())==
                dict(schema=1,owner='cec_thermal_continuation'),
                'completed_numeric_cache_owner_changed')
        require(len(rows)<=16 and all(not row.is_symlink()and(
            row.is_file()and(row.name in('thermal-numerical-owner.json','latest.json')or
                row.name.startswith('state-')and row.suffix in('.npz','.tmp'))or
            folder==root and row in children and row.is_dir())for row in rows),
            'completed_numeric_cache_contains_unowned_files')
        inventory.append((folder,[row for row in rows if row.is_file()]))
    for folder,files in inventory:
        # Keep ownership durable until all data files have retired. The only
        # ownerless recovery state is an empty directory, handled above.
        for row in sorted(files,key=lambda item:item.name=='thermal-numerical-owner.json'):
            row.unlink()
        folder.rmdir()


def advance(workbench, path, job):
    """Advance a single frozen candidate and return a final or pending receipt."""
    from .execution import run
    from .completed_requirements import thermal_join

    path=Path(path);directory=path.parent;target=directory/'thermal.json'
    state_path=directory/'thermal-progress.json'
    binding=digest({key:job.get(key)for key in (
        'token','source','source_sha256','source_family','code_identity','board',
        'authority_inputs','environment_identity','native_tool_identity','library_identity')})
    candidate_sha=inspection.sha(job['candidate'])
    with (directory/'thermal-transport.lock').open('a')as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return dict(complete=False,status='waiting_for_receiver_slot',job=job['token'],gate='thermal')
        if target.is_file():return json.loads(target.read_text())
        if state_path.is_file():
            state=json.loads(state_path.read_text())
            require(state.get('schema')==1 and state.get('binding')==binding
                    and state.get('candidate_sha256')==candidate_sha,
                    'thermal_transport_source_candidate_or_observer_changed')
        else:
            state=dict(schema=1,binding=binding,candidate_sha256=candidate_sha,
                phase='topology',scenario=0,leaves=[0,0],revisions=[0,0],limits=[None,None],
                started=time.time(),transport=[])

        def finish(result):
            result['native_observers']=state['transport']
            result['resumable_numerical_leaves']=True
            record=dict(complete=True,result=result,candidate_sha256=candidate_sha,
                        elapsed_s=round(time.time()-state['started'],6))
            _write(target,record)
            return record

        def pending():
            _write(state_path,state)
            return dict(complete=False,status='running',job=job['token'],gate='thermal',
                progress=dict(phase=state['phase'],scenario=state['scenario'],
                    leaves_completed=state['leaves'],numerical_revisions=state['revisions'],
                    finite_work_unit_limits=state['limits']),candidate_sha256=candidate_sha)

        name='thermal_topology'if state['phase']=='topology'else (
            'thermal_solve_'+str(state['scenario'])+'_'+str(state['leaves'][state['scenario']]).zfill(4))
        try:
            # Input preparation can commit an immutable pack and the first
            # numerical prefix. Later leaves replace only the latest state.
            fresh=state['phase']=='numerical'and not(directory/(
                'thermal-numerical-'+str(state['scenario']))/'numeric-inputs'/'latest.json').is_file()
            reserve=(2 if fresh else 1)*MAX_PACK_BYTES
            require(_job_bytes(directory)+reserve<=MAX_JOB_BYTES,
                    'thermal_shared_job_storage_headroom_exhausted')
            receipt=run(workbench,job['token'],name)
            require(_job_bytes(directory)<=MAX_JOB_BYTES,'thermal_shared_job_storage_budget_exceeded')
        except Exception as exc:
            receipt=dict(complete=False,error=type(exc).__name__+':'+str(exc))
        result=receipt.get('result',{})
        state['transport'].append(dict(step=name,complete=receipt.get('complete')is True,
            pending=result.get('pending')is True,error=receipt.get('error'),elapsed_s=receipt.get('elapsed_s')))
        if state['phase']=='topology':
            if receipt.get('complete')is not True or result.get('complete')is not True or result.get('ok')is not True:
                return finish(dict(ok=False,complete=False,errors=[
                    'completed_native_thermal_topology_failed_or_unknown'],topology=result,
                    transport_error=receipt.get('error'),release_authority=False))
            state['phase']='numerical'
            return pending()

        scenario=state['scenario'];index=state['leaves'][scenario]
        require(0<=scenario<2 and type(index)is int and 0<=index<MAX_WORK_UNITS,
                'bounded_two_scenario_thermal_transport_required')
        if receipt.get('complete')is True and result.get('pending')is True:
            progress=result.get('continuation_progress',{})
            revision=progress.get('revision');limit=progress.get('finite_work_unit_limit')
            try:
                require(not result.get('errors')and type(revision)is int
                    and state['revisions'][scenario]<revision
                    and type(limit)is int and 1<=limit<=MAX_WORK_UNITS
                    and revision<=limit and index+1<limit
                    and state['limits'][scenario]in(None,limit),
                    'thermal_transport_requires_strict_finite_numerical_progress')
            except ValueError as exc:
                return finish(dict(ok=False,complete=False,errors=[str(exc)],
                    refused_progress=progress,release_authority=False))
            state['revisions'][scenario]=revision;state['limits'][scenario]=limit
            state['leaves'][scenario]=index+1
            return pending()

        # Retain each complete independent scenario, including known physical
        # qualification gaps. A failed first solve does not hide the second.
        _write(directory/('thermal-scenario-'+str(scenario)+'.json'),result)
        if receipt.get('complete')is True and result.get('complete')is True:
            _retire_completed_numeric_cache(directory,scenario)
        state['leaves'][scenario]=index+1
        if scenario==0:
            state['scenario']=1
            return pending()
        reports=[json.loads((directory/('thermal-scenario-'+str(i)+'.json')).read_text())for i in range(2)]
        return finish(thermal_join(job['candidate'],reports,board_hint=job['board']))
