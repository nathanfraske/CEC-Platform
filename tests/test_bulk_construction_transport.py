"""Finalization must settle in independently restarted native processes."""
import json
from types import SimpleNamespace

import pytest

from cec_campaign import construction_transport as transport,execution
from cec_campaign.identity import inspection


@pytest.fixture
def harness(tmp_path,monkeypatch):
    token='d'*24;directory=tmp_path/token;directory.mkdir()
    candidate=directory/'candidate.kicad_pcb';candidate.write_text('copied reviewed source')
    path=directory/'job.json';job=dict(token=token,candidate=str(candidate),source='immutable-source',
        source_sha256='f'*64,request=dict(kind='bulk_edit',revision='c'*24),code_identity={'native':'v1'})
    path.write_text(json.dumps(job));calls=[];fault={}
    workbench=SimpleNamespace(_job=lambda value:(path,job),workspace=tmp_path)
    outer=execution.run
    def leaf(wb,requested,step,**kwargs):
        if step=='construct':return outer(wb,requested,step,**kwargs)
        target=directory/(step+'.json')
        if target.is_file():return json.loads(target.read_text())
        calls.append(step)
        if fault.get('leaf')==step:result=dict(complete=False,error='bounded native failure')
        elif step=='construct_frame':
            candidate.write_text('same-process fill fixed point')
            result=dict(complete=True,result=dict(ok=True,complete=True,transaction_kind='bulk_edit',
                revision=job['request']['revision'],fill=dict(stable=True)))
        else:
            stable=step=='construct_fill_2'and not fault.get('never_stable')
            if not stable:candidate.write_text('fresh native fill '+step)
            result=dict(complete=True,result=dict(ok=True,complete=True,
                exact_fresh_process_fill_stable=stable,fill=dict(stable=True)))
        result['candidate_sha256']=inspection.sha(candidate)
        target.write_text(json.dumps(result));return result
    monkeypatch.setattr(execution,'run',leaf)
    return SimpleNamespace(advance=lambda:outer(workbench,token,'construct'),candidate=candidate,
        job=job,directory=directory,calls=calls,fault=fault)


def test_same_process_fixed_point_is_not_published_until_fresh_native_leaf_agrees(harness):
    h=harness
    assert h.advance()['status']=='running'and not(h.directory/'construct.json').exists()
    assert h.advance()['status']=='running'and not(h.directory/'construct.json').exists()
    completed=h.advance()
    assert h.calls==['construct_frame','construct_fill_1','construct_fill_2']
    assert completed['complete']and completed['result']['fresh_process_fill_fixed_point']
    assert completed['result']['fresh_native_fill_passes']==2
    assert h.advance()==completed and len(h.calls)==3
    h.candidate.write_text('outside edit after frozen completion')
    with pytest.raises(ValueError,match='checked_candidate_changed'):h.advance()


def test_nonconverging_saved_copper_stops_after_finite_fresh_passes(harness):
    h=harness;h.fault['never_stable']=True
    for _ in range(4):result=h.advance()
    assert not result['complete']and result['error']=='fresh_process_native_fill_did_not_converge_in_three_passes'
    assert h.calls==['construct_frame','construct_fill_1','construct_fill_2','construct_fill_3']
    assert h.advance()==result and len(h.calls)==4


def test_failed_native_leaf_is_not_retried_or_sold_as_constructed(harness):
    h=harness;h.fault['leaf']='construct_fill_1'
    h.advance();result=h.advance()
    assert not result['complete']and 'bounded native failure'in result['error']
    assert h.advance()==result and len(h.calls)==2


def test_outside_mutation_between_unperformed_leaves_refuses_resume(harness):
    h=harness;h.advance();h.candidate.write_text('outside mutation')
    with pytest.raises(ValueError,match='uncommitted_finalization_candidate_changed'):h.advance()
    assert len(h.calls)==1


def test_committed_leaf_recovers_after_controller_loss_before_progress_write(harness,monkeypatch):
    h=harness;h.advance();write=transport._write;failed=[False]
    def interrupted(path,value):
        if path.name=='construct-progress.json'and value.get('phase')==2 and not failed[0]:
            failed[0]=True;raise OSError('simulated controller loss after native commit')
        return write(path,value)
    monkeypatch.setattr(transport,'_write',interrupted)
    with pytest.raises(OSError):h.advance()
    assert h.advance()['status']=='running'
    result=h.advance()
    assert result['complete']and h.calls==['construct_frame','construct_fill_1','construct_fill_2']
