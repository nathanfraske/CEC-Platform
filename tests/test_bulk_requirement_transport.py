"""Finite functional transport/cache contracts; native physics is tested separately."""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from cec_campaign import completed_requirements as requirements
from cec_campaign import execution, identity, protocol, receivers
from cec_campaign.workbench import Workbench


@pytest.fixture
def transport(tmp_path, monkeypatch):
    """Real worker/coordinator/cache plumbing over explicit synthetic observations."""
    import cec_force_current as force
    import cec_campaign.workbench as controller

    source=tmp_path/"source"/"control.kicad_pcb"
    source.parent.mkdir();source.write_text("synthetic source identity, no native physics claim")
    epoch={"src/cec_campaign/edit_ops.py":"editor-v1",
           "src/cec_campaign/completed_requirements.py":"physics-v1"}
    records={};calls=[];bounded=[];fault={};next_job=0
    workbench=SimpleNamespace(workspace=tmp_path)
    workbench._job=lambda token:records[token]
    monkeypatch.setattr(controller,"Workbench",lambda *args,**kwargs:workbench)
    monkeypatch.setattr(receivers,"code_identity",lambda:dict(epoch))
    monkeypatch.setattr(force,"_family",lambda path,hint:identity.family(path))
    monkeypatch.setattr(requirements,"observation_code_identity",
                        lambda:identity.observation_code_identity(epoch))

    def observe(path,checker_id,*,board_hint,timeout_s=8.0):
        assert timeout_s<=8.0
        path=Path(path);side="source"if path==source else"candidate"
        calls.append((str(path),side,checker_id))
        selected=fault.get((side,checker_id))
        if selected=="error":raise RuntimeError("synthetic native constituent deadline")
        verdict=dict(ok=None if selected=="unknown"else True,
                     detail="unresolved physical fact"if selected=="unknown"else"synthetic observed requirement",
                     payload=None)
        return dict(schema=1,ok=True,complete=True,errors=[],checker_id=checker_id,
                    source=str(path.resolve()),board_hint=board_hint,source_family=identity.family(path),
                    observer_code_identity=identity.observation_code_identity(epoch),
                    rule=dict(id=checker_id),resolved_parameters={"unchanged_threshold":1},
                    dependency_scope=dict(kind="synthetic_bound_input",sha256=identity.inspection.sha(path)),
                    verdict=verdict,elapsed_s=.001,release_authority=False)
    monkeypatch.setattr(requirements,"observe",observe)

    def run_leaf(command,*,timeout):
        assert 0<timeout<10
        job_path,step,output=command[-3:]
        bounded.append((step,timeout))
        receivers.worker(job_path,step,output)
        return ""
    monkeypatch.setattr(identity.inspection,"bounded",run_leaf)

    def job(content="candidate-v1",**changes):
        nonlocal next_job
        next_job+=1;token=f"{next_job:024x}";directory=tmp_path/token;directory.mkdir()
        candidate=directory/"control.kicad_pcb";candidate.write_text(content)
        data=dict(token=token,board="arbitrary-source-contract-family",source=str(source),
                  source_sha256=identity.inspection.sha(source),source_family=identity.family(source),
                  candidate=str(candidate),code_identity=dict(epoch),footprint_table_sha256="bound-table",
                  reporting_build="bound-native-build",native_tool_identity={"engine":"native-v1"},
                  library_identity={"library":"actual-source-library-v1"},
                  authority_inputs={"policy":"source-policy-v1"},environment_identity={"policy-env":"v1"},
                  request=dict(kind="bulk_edit"))
        data.update(changes);path=directory/"job.json";path.write_text(json.dumps(data));records[token]=(path,data)
        return path,data

    def functional(path):
        output=Path(path).parent/"functional.json"
        receivers.worker(path,"functional",output)
        return json.loads(output.read_text())["result"]

    return SimpleNamespace(source=source,epoch=epoch,calls=calls,bounded=bounded,fault=fault,
                           job=job,functional=functional,workbench=workbench)


def test_all_26_observers_are_finite_and_the_second_candidate_reuses_only_source(transport):
    first,_=transport.job();result=transport.functional(first)
    assert len(requirements.CHECKER_IDS)==13
    assert result["ok"] and result["complete"] and result["every_finite_observer_attempted"]
    expected={(side,cid)for side in("source","candidate")for cid in requirements.CHECKER_IDS}
    assert {(row["side"],row["checker_id"])for row in result["native_observers"]}==expected
    assert len(transport.calls)==len(transport.bounded)==26
    assert not any(row["source_observation_reused"]for row in result["native_observers"])

    second,_=transport.job("different actual candidate identity")
    again=transport.functional(second)
    assert again["ok"] and len(transport.calls)==39
    assert len([row for row in transport.calls if row[1]=="source"])==13
    assert len([row for row in transport.calls if row[1]=="candidate"])==26
    assert all(row["source_observation_reused"]is(row["side"]=="source")for row in again["native_observers"])
    assert all(timeout<10 for _,timeout in transport.bounded)


def test_editor_epoch_keeps_source_observations_but_physical_epoch_remeasures_them(transport):
    path,_=transport.job();assert transport.functional(path)["ok"]
    transport.epoch["src/cec_campaign/edit_ops.py"]="editor-v2"
    path,_=transport.job("candidate after editor change")
    assert transport.functional(path)["ok"] and len(transport.calls)==39
    transport.epoch["src/cec_campaign/completed_requirements.py"]="physics-v2"
    path,_=transport.job("candidate after physical observer change")
    result=transport.functional(path)
    assert result["ok"] and len(transport.calls)==65
    assert not any(row["source_observation_reused"]for row in result["native_observers"])


@pytest.mark.parametrize("fault",["error","unknown"])
def test_one_constituent_fault_does_not_hide_any_other_required_observation(transport,fault):
    cid=requirements.CHECKER_IDS[0];transport.fault[("source"if fault=="error"else"candidate",cid)]=fault
    path,_=transport.job();result=transport.functional(path)
    assert not result["ok"] and result["every_finite_observer_attempted"]
    assert len(result["native_observers"])==len(transport.calls)==26
    assert {(side,checker)for _,side,checker in transport.calls}=={
        (side,checker)for side in("source","candidate")for checker in requirements.CHECKER_IDS}
    if fault=="error":
        assert result["errors"] and any(row["error"]for row in result["native_observers"])
        assert not list((transport.workbench.workspace/"source-observations").glob("*.running.json"))
    else:assert result["blockers"]


def test_incomplete_source_observation_is_not_cached_as_a_positive_completion(transport):
    cid=requirements.CHECKER_IDS[0];transport.fault[("source",cid)]="error"
    path,_=transport.job();assert not transport.functional(path)["ok"]
    transport.fault.clear()
    path,_=transport.job("new completed candidate after constituent infrastructure failure")
    result=transport.functional(path)
    assert result["ok"]
    assert len(transport.calls)==40  # 13+13, then missing source1 plus candidate13
    source=[row for row in result["native_observers"]if row["side"]=="source"]
    assert sum(row["source_observation_reused"]for row in source)==12


@pytest.mark.parametrize("field",["source_family","authority_inputs","environment_identity",
                                  "library_identity","native_tool_identity","footprint_table_sha256"])
def test_source_cache_is_bound_to_physical_inputs_not_just_source_filename(transport,field):
    _,job=transport.job();changed=deepcopy(job)
    changed[field]={"different":"physical binding"}
    step="requirements_source_"+requirements.CHECKER_IDS[0]
    assert execution._cache_path(transport.workbench.workspace,job,step)!=execution._cache_path(
        transport.workbench.workspace,changed,step)


def test_failed_functional_join_does_not_stop_the_remaining_final_checklist(tmp_path,monkeypatch):
    import cec_campaign.workbench as controller
    token="f"*24;directory=tmp_path/token;directory.mkdir()
    candidate=directory/"candidate.kicad_pcb";candidate.write_text("synthetic candidate identity")
    path=directory/"job.json";path.write_text(json.dumps(dict(token=token,candidate=str(candidate))))
    attempted=[];transitions=[]
    fake=SimpleNamespace(verdict=lambda _token:dict(ok=False,failed=["functional: failed or unknown"]),
                         journal=SimpleNamespace(transition=lambda *args:transitions.append(args)))
    monkeypatch.setattr(controller,"Workbench",lambda *args:fake)
    def run(workbench,_token,step):
        attempted.append(step)
        if step=="construct":return dict(complete=True,result=dict(transaction_kind="bulk_edit"))
        return dict(complete=step!="functional",error="synthetic functional timeout"if step=="functional"else None,
                    result=dict(ok=step!="functional",complete=step!="functional"))
    monkeypatch.setattr(execution,"run",run)
    execution.validate_worker(path)
    result=json.loads((directory/"validate.json").read_text())
    gates=execution.required_gates(dict(transaction_kind="bulk_edit"))
    assert attempted==["construct",*gates]
    assert not result["ok"] and set(result["gate_diagnostics"])==set(gates)
    assert not result["gate_diagnostics"]["functional"]["passed"]
    assert "thermal"in result["gate_diagnostics"]and transitions[-1][1]=="failed"


def test_functional_transport_is_only_a_check_not_an_alias_for_old_staging():
    assert not hasattr(Workbench,"stage") and not hasattr(Workbench,"plan_cell")
    assert "functional"in protocol.TOOL_PARAMETERS["check"]["gate"]["enum"]
    with pytest.raises(ValueError,match="known_workbench_tool"):
        protocol.dispatch(object(),"stage",{})


@pytest.mark.parametrize("damage",["source_sha","malformed_json"])
def test_bad_source_cache_is_blocking_but_does_not_abort_the_finite_observer_denominator(transport,damage):
    path,_=transport.job();assert transport.functional(path)["ok"]
    path,data=transport.job("another candidate with damaged cached observation")
    cache=execution._cache_path(transport.workbench.workspace,data,
          "requirements_source_"+requirements.CHECKER_IDS[0])
    if damage=="source_sha":
        saved=json.loads(cache.read_text());saved["source_sha256"]="f"*64
        cache.write_text(json.dumps(saved))
    else:cache.write_text("{incomplete source observation JSON")
    result=transport.functional(path)
    assert not result["ok"] and result["every_finite_observer_attempted"]
    assert len(result["native_observers"])==26
    assert len([row for row in transport.calls if row[1]=="candidate"])==26
    assert any(row["error"]for row in result["native_observers"])


def test_cache_preflight_exception_is_persisted_and_does_not_abort_other_final_gates(tmp_path,monkeypatch):
    import cec_campaign.workbench as controller
    token="e"*24;directory=tmp_path/token;directory.mkdir()
    candidate=directory/"candidate.kicad_pcb";candidate.write_text("synthetic final candidate")
    path=directory/"job.json";path.write_text(json.dumps(dict(token=token,candidate=str(candidate))))
    attempted=[];transitions=[]
    fake=SimpleNamespace(verdict=lambda _token:dict(ok=False,failed=["native_source: failed or unknown"]),
                         journal=SimpleNamespace(transition=lambda *args:transitions.append(args)))
    monkeypatch.setattr(controller,"Workbench",lambda *args:fake)
    def run(_workbench,_token,step):
        attempted.append(step)
        if step=="construct":return dict(complete=True,result=dict(transaction_kind="bulk_edit"))
        if step=="native_source":raise ValueError("cached_source_report_changed")
        return dict(complete=True,result=dict(ok=True,complete=True))
    monkeypatch.setattr(execution,"run",run)
    execution.validate_worker(path)
    result=json.loads((directory/"validate.json").read_text())
    gates=execution.required_gates(dict(transaction_kind="bulk_edit"))
    assert attempted==["construct",*gates] and set(result["gate_diagnostics"])==set(gates)
    failed=result["gate_diagnostics"]["native_source"]
    assert not result["ok"] and not failed["passed"] and "cached_source_report_changed"in failed["error"]
    receipt=json.loads((directory/"native_source.json").read_text())
    assert receipt["complete"]is False and "cached_source_report_changed"in receipt["error"]
    assert transitions[-1][1]=="failed"
