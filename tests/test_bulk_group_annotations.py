"""Native layout groups may regenerate without altering engineering authority."""
import json
import time
import uuid

import pcbnew
import pytest

import cec_additive_route_receiving as native
import cec_field_coupling as field
import cec_native_construction_frame as frame
from cec_campaign import bulk_receiving, edit_ops, protocol
from test_bulk_edit_sessions import fixture


def apply(board, operations, name="generic-group-edit"):
    return edit_ops.apply(board, operations, identity=name, deadline=time.monotonic()+8.)


def save(board, path):
    field._save_field_snapshot(board, path)
    return path


def test_new_rebound_and_retired_cec_groups_preserve_actual_material(tmp_path):
    board, source, fp, track, via = fixture(tmp_path)
    name = "CEC_NEW_DERIVED_KIND|arbitrary-terminal|annotation-is-not-a-rating"
    report = apply(board, [dict(kind="group_create", name=name, members=[fp, track])])
    group = report["operations"][0]["group_uuid"]
    candidate = save(board, tmp_path/"grouped.kicad_pcb")
    received = bulk_receiving.receive(source, candidate)
    assert received["ok"] and received["complete"], received
    assert received["derived_layout_groups_received"] == 1
    assert received["group_metadata_grants_engineering_authority"] is False
    report = apply(board, [dict(kind="group_rebind", uuid=group,
                   name="CEC_LOCAL_SUPPLY_ALLOCATION_V1|a|b|c", members=[via, track])])
    assert report["operations"][0]["engineering_authority_granted"] is False
    received = bulk_receiving.receive(source, save(board, tmp_path/"rebound.kicad_pcb"))
    assert received["ok"], received
    tracks_before={edit_ops.uid(item) for item in board.GetTracks()}
    apply(board, [dict(kind="group_remove", uuids=[group])])
    assert {edit_ops.uid(item) for item in board.GetTracks()} == tracks_before
    received=bulk_receiving.receive(source, save(board, tmp_path/"retired.kicad_pcb"))
    assert received["ok"] and received["derived_layout_groups_received"] == 0, received


def test_existing_source_group_may_regenerate_without_restoring_old_owner_history(tmp_path):
    board, source, fp, track, via = fixture(tmp_path)
    group=apply(board,[dict(kind="group_create",name="CEC_LOCAL_SUPPLY_ALLOCATION_V1|old|tap|",
                           members=[track])])["operations"][0]["group_uuid"]
    save(board,source)
    apply(board,[dict(kind="group_rebind",uuid=group,name="CEC_REGENERATED_FROM_NEW_LAYOUT",members=[via])])
    received=bulk_receiving.receive(source,save(board,tmp_path/"changed-source-group.kicad_pcb"))
    assert received["ok"],received
    apply(board,[dict(kind="group_remove",uuids=[group])])
    received=bulk_receiving.receive(source,save(board,tmp_path/"removed-source-group.kicad_pcb"))
    assert received["ok"],received


def test_nested_group_rebinding_and_retirement_have_stable_native_roundtrip(tmp_path):
    board, source, fp, track, via = fixture(tmp_path)
    board=pcbnew.LoadBoard(str(source))
    child=apply(board,[dict(kind="group_create",name="",members=[track])],"child")["operations"][0]["group_uuid"]
    parent=apply(board,[dict(kind="group_create",name="parent",members=[child,via])],"parent")["operations"][0]["group_uuid"]
    apply(board,[dict(kind="group_rebind",uuid=child,name="new child",members=[fp]),
                 dict(kind="group_rebind",uuid=parent,name="new parent",members=[track,child,via])])
    path=tmp_path/"private-frame.kicad_pcb"
    receipt=frame.write(board,path,time.monotonic()+8.)
    reopened=frame.read(path,receipt,time.monotonic()+8.,context_board=board)
    assert {edit_ops.uid(g) for g in reopened.Groups()} == {child,parent}
    received=bulk_receiving.receive(source,save(reopened,tmp_path/"nested.kicad_pcb"))
    assert received["ok"],received
    apply(reopened,[dict(kind="group_remove",uuids=[parent])])
    assert {edit_ops.uid(g) for g in reopened.Groups()} == {child}
    assert len(list(reopened.GetTracks())) == 2


@pytest.mark.parametrize("fault",["missing","duplicate","self","cycle","two_parents","name"])
def test_group_edit_refuses_invalid_graph_before_native_mutation(tmp_path,fault):
    board, source, fp, track, via = fixture(tmp_path)
    child=apply(board,[dict(kind="group_create",name="child",members=[track])],"child")["operations"][0]["group_uuid"]
    parent=apply(board,[dict(kind="group_create",name="parent",members=[child])],"parent")["operations"][0]["group_uuid"]
    members={"missing":[str(uuid.uuid4())],"duplicate":[via,via],"self":[child],
             "cycle":[parent],"two_parents":[child],"name":[track]}[fault]
    if fault=="two_parents":op=dict(kind="group_create",name="other",members=members)
    else:op=dict(kind="group_rebind",uuid=child,name=None if fault=="name"else"edit",members=members)
    before=frame.binding(board,time.monotonic()+8.)
    with pytest.raises(ValueError):apply(board,[op],fault)
    assert frame.binding(board,time.monotonic()+8.) == before


@pytest.mark.parametrize("fault",["missing","duplicate","self","cycle","two_parents","members_scalar","name_scalar"])
def test_saved_group_graph_is_received_before_native_candidate_load(tmp_path,monkeypatch,fault):
    board, source, fp, track, via = fixture(tmp_path)
    root,_=native._nodes(source);first,second=str(uuid.uuid4()),str(uuid.uuid4())
    members=[track]
    if fault=="missing":members=[str(uuid.uuid4())]
    if fault=="duplicate":members=[track,track]
    if fault=="self":members=[first]
    if fault=="cycle":members=[second]
    if fault=="members_scalar":members=[["not-a-native-uuid"]]
    name=["invalid"]if fault=="name_scalar"else json.dumps("CEC_any_derived_name")
    root.append(["group",name,["uuid",first],["members",*members]])
    if fault in ("cycle","two_parents"):
        root.append(["group",json.dumps("other"),["uuid",second],
                     ["members",first if fault=="cycle"else track]])
    candidate=tmp_path/"invalid.kicad_pcb";candidate.write_text(native._render(root)+"\n")
    def forbidden(*args):raise AssertionError("Malformed group graph reached the native loader")
    monkeypatch.setattr(bulk_receiving,"_boards",forbidden)
    result=bulk_receiving.receive(source,candidate)
    assert not result["ok"] and not result["complete"] and result["errors"],result


def test_deliberate_edit_can_move_locked_layout_and_preserves_locked_definition(tmp_path):
    board, source, fp, track, via = fixture(tmp_path)
    footprint=next(iter(board.GetFootprints()));footprint.SetLocked(True)
    # A second real terminal makes the disconnection meaningful. A dangling
    # retained track alone is no longer an immutable terminal obligation.
    endpoint=pcbnew.FOOTPRINT(board);endpoint.SetReference('J_OTHER');board.Add(endpoint)
    pad=pcbnew.PAD(endpoint);pad.SetNumber('1');pad.SetNet(board.FindNet('A'))
    pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD);pad.SetLayerSet(pcbnew.PAD.SMDMask())
    pad.SetSize(pcbnew.VECTOR2I(500000,500000))
    pad.SetPosition(pcbnew.VECTOR2I(14000000,10000000));endpoint.Add(pad)
    save(board,source)
    result=apply(board,[dict(kind="poses",poses=[dict(uuid=fp,at_nm=[21000000,10000000],rotation_deg=0)])])
    assert result["changed_locked_layout_uuids"] == [fp]
    assert footprint.IsLocked()
    received=bulk_receiving.receive(source,save(board,tmp_path/"locked-layout-moved.kicad_pcb"))
    assert received["ok"],received
    assert not bulk_receiving.bulk_partitions(source,tmp_path/"locked-layout-moved.kicad_pcb",board_hint="synthetic")["ok"]


def test_group_schema_contains_no_budget_or_lock_waiver_fields():
    schemas={row["properties"]["kind"]["const"]:row for row in protocol._EDIT_OPS}
    for kind in ("group_create","group_rebind","group_remove"):
        assert kind in schemas and schemas[kind]["additionalProperties"] is False
        assert not {"current_a","required_width_nm","allow_locked_uuids"} & schemas[kind]["properties"].keys()


def test_empty_group_rebind_explicitly_retires_metadata_and_cascading_parent_references(tmp_path):
    board,source,fp,track,via=fixture(tmp_path)
    child=apply(board,[dict(kind="group_create",name="child",members=[track])],"child")["operations"][0]["group_uuid"]
    parent=apply(board,[dict(kind="group_create",name="parent",members=[child])],"parent")["operations"][0]["group_uuid"]
    result=apply(board,[dict(kind="group_rebind",uuid=child,name="retired",members=[])])
    assert set(result["operations"][0]["retired_empty_group_uuids"]) == {child,parent}
    assert not list(board.Groups()) and len(list(board.GetTracks())) == 2
    assert bulk_receiving.receive(source,save(board,tmp_path/"retired-empty.kicad_pcb"))["ok"]
    with pytest.raises(ValueError,match="new_native_group_requires_members"):
        apply(board,[dict(kind="group_create",name="empty",members=[])])


def test_removing_last_group_member_preserves_private_revision_without_ghost_metadata(tmp_path):
    board,source,fp,track,via=fixture(tmp_path)
    group=apply(board,[dict(kind="group_create",name="CEC_derived",members=[track])])["operations"][0]["group_uuid"]
    report=apply(board,[dict(kind="remove_copper",uuids=[track])])
    assert report["operations"][0]["retired_empty_group_uuids"] == [group]
    assert not list(board.Groups())
    path=tmp_path/"private.kicad_pcb"
    receipt=frame.write(board,path,time.monotonic()+8.)
    assert frame.read(path,receipt,time.monotonic()+8.,context_board=board) is not None
