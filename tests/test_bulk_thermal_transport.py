"""Finite native-leaf transport survives client stops and rejects false progress."""
import json
from types import SimpleNamespace

import pytest

from cec_campaign import execution,thermal_transport as transport
import cec_campaign.completed_requirements as physics


@pytest.fixture
def harness(tmp_path,monkeypatch):
    token='a'*24;directory=tmp_path/token;directory.mkdir()
    candidate=directory/'board.kicad_pcb';candidate.write_text('frozen synthetic candidate')
    path=directory/'job.json';job=dict(token=token,candidate=str(candidate),board='portable-board',
        source='source',source_sha256='f'*64,source_family={'a':'b'},code_identity={'observer':'v1'})
    path.write_text(json.dumps(job));calls=[];fault={}
    workbench=SimpleNamespace(_job=lambda value:(path,job),workspace=tmp_path)
    outer=execution.run
    def leaf(wb,requested,step,**kwargs):
        if step=='thermal':return outer(wb,requested,step,**kwargs)
        calls.append(step)
        if step=='thermal_topology':return dict(complete=True,result=dict(ok=True,complete=True))
        _,_,scenario,index=step.split('_');index=int(index)
        if fault.get('error')and scenario=='0':raise ValueError('actual native leaf transport refused')
        if index<2:
            revision=[1,3][index];limit=10
            if index==1:
                if fault.get('progress')=='same':revision=1
                if fault.get('progress')=='boolean':revision=True
                if fault.get('progress')=='limit':limit=11
                if fault.get('progress')=='unbounded':limit=4097
            return dict(complete=True,result=dict(complete=False,pending=True,errors=[],
                continuation_progress=dict(revision=revision,finite_work_unit_limit=limit)))
        return dict(complete=True,result=dict(complete=True,scenario=scenario,
            inputs=dict(missing_qualification_facts=['no installed case'])))
    def join(path,reports,*,board_hint):
        return dict(complete=all(row.get('complete')is True for row in reports),ok=False,
            design_screen_ok=all(row.get('complete')is True for row in reports),
            physical_qualification_gaps=[row.get('inputs',{})for row in reports],
            errors=['installed qualification missing'],release_authority=False)
    monkeypatch.setattr(execution,'run',leaf);monkeypatch.setattr(physics,'thermal_join',join)
    return SimpleNamespace(outer=outer,workbench=workbench,job=job,path=path,directory=directory,
        calls=calls,fault=fault,advance=lambda:outer(workbench,token,'thermal'))


def test_each_call_performs_at_most_one_leaf_and_client_restart_resumes_exact_prefix(harness):
    h=harness
    for index in range(7):
        result=h.advance()
        assert len(h.calls)==index+1
        if index<6:assert result['status']=='running'and not result['complete']
    assert result['complete']and result['result']['design_screen_ok']
    assert not result['result']['ok']and result['result']['physical_qualification_gaps']
    assert h.calls==['thermal_topology',*[f'thermal_solve_{side}_{index:04}'
        for side in range(2)for index in range(3)]]
    # New controller objects use persisted scalar progress and the same final
    # evidence. No source/candidate native operation is repeated.
    h.workbench=SimpleNamespace(_job=lambda value:(h.path,h.job),workspace=h.directory.parent)
    assert h.outer(h.workbench,h.job['token'],'thermal')==result
    assert len(h.calls)==7


@pytest.mark.parametrize('fault',['same','boolean','limit','unbounded'])
def test_no_progress_or_changed_finite_plan_blocks_instead_of_identical_retry(harness,fault):
    h=harness;h.fault['progress']=fault
    assert h.advance()['status']=='running'
    assert h.advance()['status']=='running'
    result=h.advance()
    assert result['complete']and not result['result']['ok']
    assert result['result']['errors']==['thermal_transport_requires_strict_finite_numerical_progress']
    assert h.advance()==result and len(h.calls)==3


def test_first_scenario_transport_fault_does_not_hide_independent_confirmation(harness):
    h=harness;h.fault['error']=True
    while True:
        result=h.advance()
        if result.get('status')!='running':break
    assert h.calls==['thermal_topology','thermal_solve_0_0000',
        'thermal_solve_1_0000','thermal_solve_1_0001','thermal_solve_1_0002']
    assert not result['result']['ok']and not result['result']['complete']
    assert any(row.get('error')for row in result['result']['native_observers'])


def test_pending_controller_binds_candidate_and_observer_epoch(harness):
    h=harness;h.advance();h.job['code_identity']['observer']='v2'
    with pytest.raises(ValueError,match='thermal_transport_source_candidate_or_observer_changed'):
        h.advance()
    assert len(h.calls)==1


def test_shared_storage_headroom_refuses_before_launching_any_native_work(harness,monkeypatch):
    monkeypatch.setattr(transport,'_job_bytes',lambda _:transport.MAX_JOB_BYTES)
    h=harness;result=h.advance()
    assert not result['result']['ok']and not h.calls
    assert 'thermal_shared_job_storage_headroom_exhausted'in result['result']['transport_error']


def test_completed_scenario_retires_owned_preparation_inputs_and_latest_only(tmp_path):
    root=tmp_path/'thermal-numerical-0'
    for folder in(root,root/'preparation',root/'numeric-inputs'):
        folder.mkdir(parents=True,exist_ok=True)
        (folder/'thermal-numerical-owner.json').write_text(json.dumps(
            dict(schema=1,owner='cec_thermal_continuation')))
        (folder/'latest.json').write_text('{}')
        (folder/'state-000001.npz').write_bytes(b'typed derived fixture')
    receipt=tmp_path/'thermal-scenario-0.json';receipt.write_text('{"complete":true}')
    unrelated=tmp_path/'review-notes.txt';unrelated.write_text('retain')
    transport._retire_completed_numeric_cache(tmp_path,0)
    assert not root.exists()
    assert receipt.read_text()=='{"complete":true}'and unrelated.read_text()=='retain'


def test_completed_cache_retirement_refuses_unowned_preparation_files(tmp_path):
    root=tmp_path/'thermal-numerical-0';folder=root/'preparation';folder.mkdir(parents=True)
    (folder/'thermal-numerical-owner.json').write_text(json.dumps(
        dict(schema=1,owner='cec_thermal_continuation')))
    unrelated=folder/'user-design.kicad_pcb';unrelated.write_text('must survive')
    with pytest.raises(ValueError,match='completed_numeric_cache_contains_unowned_files'):
        transport._retire_completed_numeric_cache(tmp_path,0)
    assert unrelated.read_text()=='must survive'


def test_cache_retirement_preflights_root_before_removing_owned_children(tmp_path):
    root=tmp_path/'thermal-numerical-0';folder=root/'preparation';folder.mkdir(parents=True)
    for item in(root,folder):
        (item/'thermal-numerical-owner.json').write_text(json.dumps(
            dict(schema=1,owner='cec_thermal_continuation')))
    pack=folder/'state-000001.npz';pack.write_bytes(b'owned derived data')
    unrelated=root/'design-notes.txt';unrelated.write_text('retain')
    with pytest.raises(ValueError,match='completed_numeric_cache_contains_unowned_files'):
        transport._retire_completed_numeric_cache(tmp_path,0)
    assert pack.read_bytes()==b'owned derived data'and unrelated.read_text()=='retain'


def test_cache_retirement_refuses_child_directory_alias_without_touching_target(tmp_path):
    root=tmp_path/'thermal-numerical-0';root.mkdir()
    outside=tmp_path/'independent-store';outside.mkdir()
    for folder in(root,outside):
        (folder/'thermal-numerical-owner.json').write_text(json.dumps(
            dict(schema=1,owner='cec_thermal_continuation')))
    pack=outside/'state-000001.npz';pack.write_bytes(b'independent owned data')
    (root/'preparation').symlink_to(outside,target_is_directory=True)
    with pytest.raises(ValueError,match='exact_owned_thermal_cache_directory_required'):
        transport._retire_completed_numeric_cache(tmp_path,0)
    assert pack.read_bytes()==b'independent owned data'


@pytest.mark.parametrize('empty_child',[False,True])
def test_cache_retirement_resumes_after_owner_unlink_before_empty_directory_removal(tmp_path,empty_child):
    root=tmp_path/'thermal-numerical-0';root.mkdir()
    if empty_child:
        (root/'thermal-numerical-owner.json').write_text(json.dumps(
            dict(schema=1,owner='cec_thermal_continuation')))
        (root/'preparation').mkdir()
    transport._retire_completed_numeric_cache(tmp_path,0)
    assert not root.exists()
