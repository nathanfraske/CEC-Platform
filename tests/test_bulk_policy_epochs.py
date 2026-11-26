"""Unregistered source policy and non-stem semantic companions are real epochs."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from cec_campaign import authority, execution, identity
from cec_campaign.workbench import Workbench


@pytest.fixture
def unregistered(tmp_path,monkeypatch):
    import cec_beta_manifest as manifest
    import cec_board_policy as policy
    import cec_assembly_envelope as assembly
    import cec_campaign.native as native
    repository=tmp_path/"repository";repository.mkdir()
    owner=repository/"modules"/"arbitrary-new-board";owner.mkdir(parents=True)
    source_dir=repository/"portable"/"control";source_dir.mkdir(parents=True)
    source=source_dir/"reviewed-copy.kicad_pcb";source.write_text("synthetic native identity fixture")
    declaration=owner/"pipeline-policy.json"
    declaration.write_text(json.dumps(dict(schema=1,board=owner.name,aliases=["arbitrary-alias"],
        params=dict(net_current_contracts={"/RATED":2.},current_endpoint_contracts=[]))))
    schematic=owner/"root-source-with-another-name.kicad_sch";schematic.write_text("source schematic")
    sheets=owner/"sheets";sheets.mkdir();sheet=sheets/"power.kicad_sch";sheet.write_text("hierarchical power sheet")
    symbols=owner/"library";symbols.mkdir();symbol=symbols/"part.kicad_sym";symbol.write_text("embedded project symbol source")
    bom=owner/"bom";bom.mkdir();parts=bom/"selected-parts.csv";parts.write_text("Reference,MPN\nU_ANY,selected-part\n")
    contract=owner/"manufacturer-current.json";contract.write_text('{"rated_current":2}')
    project=source_dir/"different-project-name.kicad_pro";project.write_text('{"net_settings":{}}')
    rules=source_dir/"different-project-name.kicad_dru";rules.write_text("(version 1)")
    monkeypatch.setattr(authority,"ROOT",repository)
    monkeypatch.setattr(policy,"ROOT",str(repository))
    monkeypatch.setattr(manifest,"BY_BOARD",{})
    monkeypatch.setattr(native,"_native",lambda:(None,None))
    monkeypatch.setattr(assembly,"declared_policy",lambda *args:None)
    return SimpleNamespace(repository=repository,owner=owner,source=source,policy=declaration,
        schematic=schematic,sheet=sheet,symbol=symbol,bom=parts,contract=contract,project=project,rules=rules,
        board=owner.name)


def test_actual_policy_resolver_binds_unregistered_identity_alias_and_renamed_source(unregistered):
    item=unregistered
    first=authority.inputs(item.source,item.board)
    assert first==authority.inputs(item.source,"arbitrary-alias")
    for path in (item.policy,item.schematic,item.sheet,item.symbol,item.bom,item.contract,item.project,item.rules):
        assert first[str(path)]==identity.inspection.sha(path)
    assert item.policy.name not in identity.family(item.source)
    assert item.project.name not in identity.family(item.source)


@pytest.mark.parametrize("name",["policy","schematic","sheet","symbol","bom","contract","project","rules"])
def test_every_resolved_source_authority_change_invalidates_cached_source_epoch(unregistered,name):
    item=unregistered;before=authority.inputs(item.source,item.board)
    target=getattr(item,name)
    if name=="policy":
        data=json.loads(target.read_text());data["params"]["net_current_contracts"]["/RATED"]=3.
        target.write_text(json.dumps(data))
    else:target.write_bytes(target.read_bytes()+b"\nchanged source authority\n")
    after=authority.inputs(item.source,item.board)
    assert before!=after and before[str(target)]!=after[str(target)]
    data=dict(board=item.board,source=str(item.source),source_sha256=identity.inspection.sha(item.source),
              source_family=identity.family(item.source),footprint_table_sha256="table",reporting_build="native",
              code_identity={"src/cec_pipeline/completed_requirements.py":"unchanged-physics"},
              authority_inputs=before,environment_identity={})
    first=execution._cache_path(item.repository,data,"requirements_source_through-vias-only")
    data["authority_inputs"]=after
    assert first!=execution._cache_path(item.repository,data,"requirements_source_through-vias-only")


def test_new_or_removed_nonstem_contract_cannot_hide_behind_unchanged_native_family(unregistered):
    item=unregistered;native=identity.family(item.source);before=authority.inputs(item.source,item.board)
    added=item.owner/"new-endpoint-contract.json";added.write_text('{"endpoint":"actual source terminal"}')
    after=authority.inputs(item.source,item.board)
    assert before!=after and str(added)in after and identity.family(item.source)==native
    item.contract.unlink()
    assert authority.inputs(item.source,item.board)!=after


def test_unrelated_runtime_json_descendants_do_not_invalidate_source_physics(unregistered):
    item=unregistered;before=authority.inputs(item.source,item.board)
    scratch=item.owner/"build";scratch.mkdir();(scratch/"runtime-log.json").write_text('{"candidate":"unfinished"}')
    assert authority.inputs(item.source,item.board)==before


def test_misdeclared_or_malformed_unregistered_policy_is_not_hashed_as_valid_authority(unregistered):
    item=unregistered;data=json.loads(item.policy.read_text());data["board"]="another-owner"
    item.policy.write_text(json.dumps(data))
    with pytest.raises(ValueError,match="declares board"):
        authority.inputs(item.source,item.board)
    item.policy.write_text("{malformed source policy")
    with pytest.raises(ValueError,match="cannot read"):
        authority.inputs(item.source,item.board)


def test_selected_assembly_policy_from_resolved_params_binds_actual_peer(unregistered,monkeypatch):
    import cec_assembly_envelope as assembly
    item=unregistered;peer=item.repository/"opposing.kicad_pcb";peer.write_text("selected peer")
    contract=item.repository/"assembly.json";contract.write_text("assembly physical contract")
    pair=item.repository/"pair.json";pair.write_text(json.dumps(dict(cover=dict(path=peer.name))))
    data=json.loads(item.policy.read_text());data["params"]["assembly_envelope"]=dict(
        role="carrier",contract=contract.name,pair=pair.name)
    item.policy.write_text(json.dumps(data))
    monkeypatch.setattr(assembly,"declared_policy",lambda _source,params:params.get("assembly_envelope"))
    first=authority.inputs(item.source,item.board)
    assert first[str(peer)]==identity.inspection.sha(peer)
    peer.write_text("changed selected assembly peer")
    assert authority.inputs(item.source,item.board)!=first


def test_workbench_reopen_refuses_changed_unregistered_policy_even_when_native_family_matches(unregistered,monkeypatch):
    item=unregistered;table=item.source.parent/"fp-lib-table";table.write_text("synthetic table")
    workspace=item.repository/"jobs";directory=workspace/("a"*24);directory.mkdir(parents=True)
    row=dict(board=item.board,source=str(item.source),source_sha256=identity.inspection.sha(item.source),
             source_family=identity.family(item.source),source_receipt_sha256="a"*64,
             code_identity={"immutable":"test-code"},authority_inputs=authority.inputs(item.source,item.board),
             environment_identity=authority.environment_identity(),footprint_table=str(table),
             footprint_table_sha256=identity.inspection.sha(table))
    (directory/"job.json").write_text(json.dumps(row))
    import cec_campaign.workbench as controller
    monkeypatch.setattr(controller,"code_identity",lambda:dict(row["code_identity"]))
    workbench=object.__new__(Workbench);workbench.workspace=workspace
    workbench.manifest=dict(source_receipt_sha256="a"*64)
    assert workbench._job("a"*24)[1]["authority_inputs"]==row["authority_inputs"]
    data=json.loads(item.policy.read_text());data["params"]["net_current_contracts"]["/RATED"]=3.
    item.policy.write_text(json.dumps(data))
    assert identity.family(item.source)==row["source_family"]
    with pytest.raises(ValueError,match="semantic_source_or_selected_assembly_input_changed"):
        workbench._job("a"*24)
