"""Durable finalization with independently restarted native fill compilers."""
from __future__ import annotations

import fcntl
import json
import time
from pathlib import Path

from .identity import digest,inspection,require

MAX_FRESH_PASSES=3


def _write(path,value):
    temporary=path.with_suffix(path.suffix+'.tmp')
    inspection.write_json(temporary,value);temporary.replace(path)


def advance(workbench,path,job):
    """Perform one native leaf; only a fresh-process fixed point is complete."""
    from .execution import run
    path=Path(path);directory=path.parent;target=directory/'construct.json'
    state_path=directory/'construct-progress.json'
    binding=digest({key:job.get(key)for key in('token','source','source_sha256','source_family',
        'request','code_identity','authority_inputs','environment_identity','native_tool_identity','library_identity')})
    with (directory/'construct-transport.lock').open('a')as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return dict(complete=False,status='waiting_for_receiver_slot',job=job['token'],gate='construct')
        if target.is_file():return json.loads(target.read_text())
        if state_path.is_file():
            state=json.loads(state_path.read_text())
            require(state.get('schema')==1 and state.get('binding')==binding,
                    'finalization_source_revision_or_validator_changed')
        else:
            state=dict(schema=1,binding=binding,phase=0,started=time.time(),native_leaves=[],
                candidate_sha256=inspection.sha(job['candidate'])if Path(job['candidate']).is_file()else None)
        phase=state['phase']
        require(type(phase)is int and 0<=phase<=MAX_FRESH_PASSES,'bounded_fresh_native_finalization_required')
        name='construct_frame'if phase==0 else'construct_fill_'+str(phase)
        current=inspection.sha(job['candidate'])if Path(job['candidate']).is_file()else None
        # Recover a leaf committed before its controller-state write. Any
        # other unexplained intermediate artifact change is a refusal.
        prior=directory/(name+'.json')
        committed=json.loads(prior.read_text())if prior.is_file()else None
        require(current==state['candidate_sha256']or committed and
                committed.get('candidate_sha256')==current,
                'uncommitted_finalization_candidate_changed')
        try:receipt=run(workbench,job['token'],name)
        except Exception as exc:receipt=dict(complete=False,error=type(exc).__name__+':'+str(exc))
        result=receipt.get('result',{})
        state['native_leaves'].append(dict(step=name,complete=receipt.get('complete')is True,
            candidate_sha256=receipt.get('candidate_sha256'),elapsed_s=receipt.get('elapsed_s'),
            fresh_fill_stable=result.get('exact_fresh_process_fill_stable')))
        if receipt.get('complete')is not True or result.get('complete')is not True or result.get('ok')is not True:
            failed=dict(complete=False,error='bounded_finalization_leaf_failed:'+str(receipt.get('error',result.get('errors'))),
                candidate_sha256=inspection.sha(job['candidate'])if Path(job['candidate']).is_file()else None,
                native_leaves=state['native_leaves'],release_authority=False)
            _write(target,failed);return failed
        state['candidate_sha256']=receipt['candidate_sha256']
        if phase and result.get('exact_fresh_process_fill_stable')is True:
            frame=json.loads((directory/'construct_frame.json').read_text())['result']
            final=dict(frame,fill=result['fill'],fresh_process_fill_fixed_point=True,
                fresh_native_fill_passes=phase,native_leaves=state['native_leaves'],
                independent_receiving_required=True,release_authority=False)
            record=dict(complete=True,result=final,candidate_sha256=state['candidate_sha256'],
                elapsed_s=round(time.time()-state['started'],6))
            _write(target,record);return record
        if phase==MAX_FRESH_PASSES:
            failed=dict(complete=False,error='fresh_process_native_fill_did_not_converge_in_three_passes',
                candidate_sha256=state['candidate_sha256'],native_leaves=state['native_leaves'],release_authority=False)
            _write(target,failed);return failed
        state['phase']=phase+1;_write(state_path,state)
        return dict(complete=False,status='running',job=job['token'],gate='construct',
            progress=dict(native_leaves_completed=len(state['native_leaves']),next_phase=state['phase']),
            candidate_sha256=state['candidate_sha256'])
