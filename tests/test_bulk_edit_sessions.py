"""Real native synthetic regressions for incomplete edits and final refusal."""
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pcbnew
import pytest

import cec_field_coupling as field
import cec_native_construction_frame as frame
from cec_native_items import create_empty_board
from cec_campaign import edit_ops,edits,bulk_receiving
from cec_campaign.identity import family,digest,inspection
from test_native_construction_frame import unfinished


def fixture(tmp_path,*,second_terminal=False):
    board=create_empty_board()
    for name in('A','GND'):board.Add(pcbnew.NETINFO_ITEM(board,name))
    fp=pcbnew.FOOTPRINT(board);fp.SetReference('U_EDIT');board.Add(fp)
    fp.SetPosition(pcbnew.VECTOR2I(10000000,10000000))
    pad=pcbnew.PAD(fp);pad.SetNumber('1');pad.SetNet(board.FindNet('A'))
    pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD);pad.SetLayerSet(pcbnew.PAD.SMDMask())
    pad.SetSize(pcbnew.VECTOR2I(500000,500000));pad.SetPosition(fp.GetPosition());fp.Add(pad)
    track=pcbnew.PCB_TRACK(board);track.SetNet(board.FindNet('A'));track.SetWidth(200000)
    track.SetStart(pcbnew.VECTOR2I(10000000,10000000));track.SetEnd(pcbnew.VECTOR2I(14000000,10000000));board.Add(track)
    via=pcbnew.PCB_VIA(board);via.SetNet(board.FindNet('A'));via.SetWidth(600000);via.SetDrill(300000)
    via.SetPosition(pcbnew.VECTOR2I(14000000,10000000));board.Add(via)
    if second_terminal:
        owner=pcbnew.FOOTPRINT(board);owner.SetReference('J_OTHER');board.Add(owner)
        endpoint=pcbnew.PAD(owner);endpoint.SetNumber('1');endpoint.SetNet(board.FindNet('A'))
        endpoint.SetAttribute(pcbnew.PAD_ATTRIB_SMD);endpoint.SetLayerSet(pcbnew.PAD.SMDMask())
        endpoint.SetSize(pcbnew.VECTOR2I(500000,500000))
        endpoint.SetPosition(via.GetPosition());owner.Add(endpoint)
    source=tmp_path/'source.kicad_pcb';field._save_field_snapshot(board,source)
    return board,source,edit_ops.uid(fp),edit_ops.uid(track),edit_ops.uid(via)


def bare_workbench(tmp_path):
    board,source,*ids=fixture(tmp_path)
    workspace=tmp_path/'workspace';workspace.mkdir()
    manifest=dict(source_receipt_sha256='a'*64)
    binding=dict(board='synthetic',source=str(source),source_sha256=inspection.sha(source),
                 source_family=family(source),source_receipt_sha256='a'*64)
    def make_job(name,request):
        p=workspace/('b'*24);p.mkdir(exist_ok=True)
        (p/'job.json').write_text(json.dumps(binding));return 'b'*24
    return SimpleNamespace(workspace=workspace,manifest=manifest,_row=lambda _:dict(sha256=inspection.sha(source)),
                           _make_job=make_job),source,ids


@pytest.mark.parametrize('quarter',range(4))
@pytest.mark.parametrize('back',[False,True])
def test_persistent_unfinished_authorship_remains_unfinished(tmp_path,quarter,back):
    board,barrel,source=unfinished(tmp_path,quarter,back)
    path=tmp_path/'PRIVATE-UNFINISHED.kicad_pcb'
    receipt=frame.write(board,path,time.monotonic()+8.)
    reopened=frame.read(path,json.loads(json.dumps(receipt)),time.monotonic()+8.)
    assert next(t for t in reopened.GetTracks()if edit_ops.uid(t)==edit_ops.uid(barrel)).GetNetname()=='FOREIGN'
    with pytest.raises(ValueError,match='changed_saved_identity'):
        field._save_field_snapshot(reopened,tmp_path/'NOT-FINAL.kicad_pcb')
    assert receipt['saved_board_received']is False


def test_atomic_failed_batch_does_not_publish_first_mutation(tmp_path):
    wb,source,ids=bare_workbench(tmp_path);before=source.read_bytes()
    initial=edits.begin(wb,'synthetic',inspection.sha(source),'Rebuild an entire private functional region')
    with pytest.raises(ValueError,match='unknown_bulk_edit'):
        edits.apply(wb,initial['session'],initial['revision'],[
            dict(kind='transform',uuids=[ids[0]],origin_nm=[0,0],delta_nm=[4000000,0],quarter_turns=0),
            dict(kind='invent_net',net='illegal')])
    check=edits.inspect(wb,initial['session'])
    assert check['revision']==initial['revision']and source.read_bytes()==before


def test_real_native_open_edit_reopens_branches_and_rolls_back(tmp_path):
    wb,source,ids=bare_workbench(tmp_path)
    initial=edits.begin(wb,'synthetic',inspection.sha(source),'Rebuild an entire private functional region')
    changed=edits.apply(wb,initial['session'],initial['revision'],[
        dict(kind='transform',uuids=[ids[0]],origin_nm=[0,0],delta_nm=[4000000,2000000],quarter_turns=1),
        dict(kind='remove_copper',uuids=[ids[1]])])
    assert changed['edit_integrity_ok']and not changed['connectivity_checked']and not changed['drc_checked']
    data=edits.inspect(wb,initial['session'])
    fp=next(i for i in data['items']if i['kind']=='FOOTPRINT')
    # KiCad positive angles rotate counterclockwise in its Y-down board frame.
    assert fp['at_nm']==[14000000,-8000000]and fp['rotation_deg']==90
    assert all(i['uuid']!=ids[1]for i in data['items'])
    edits.checkout(wb,initial['session'],changed['revision'],initial['revision'],'alternative')
    assert edits.inspect(wb,initial['session'])['revision']==initial['revision']
    assert edits.inspect(wb,initial['session'],changed['revision'])['revision']==changed['revision']


@pytest.mark.parametrize('fault',['source','baseline','revision','stale_head'])
def test_persistent_edit_identity_and_cas_guards(tmp_path,fault):
    wb,source,ids=bare_workbench(tmp_path)
    initial=edits.begin(wb,'synthetic',inspection.sha(source),'Rebuild an entire private functional region')
    directory=wb.workspace/'edits'/initial['session']
    if fault=='source':source.write_text(source.read_text()+'\n')
    if fault=='baseline':
        p=directory/'baseline'/source.name;p.write_text(p.read_text()+'\n')
    if fault=='revision':
        p=Path(initial['private_board']);p.write_text(p.read_text()+'\n')
    with pytest.raises(ValueError):
        edits.apply(wb,initial['session'],'0'*24 if fault=='stale_head'else initial['revision'],[
            dict(kind='split_tracks',uuids=[ids[1]])])


@pytest.mark.parametrize('fault',['net','pad','drill','lock','property','metadata','rule_area'])
def test_final_native_conservation_rejects_unauthorized_definition_changes(tmp_path,fault):
    board,source,fpuid,trackuid,viauid=fixture(tmp_path)
    fp=board.FindFootprintByReference('U_EDIT');pad=next(iter(fp.Pads()))
    if fault=='net':
        fp.SetPosition(pcbnew.VECTOR2I(20000000,10000000))
        pad.SetNet(board.FindNet('GND'))
    elif fault=='pad':pad.SetSize(pcbnew.VECTOR2I(600001,500000))
    elif fault=='drill':next(t for t in board.GetTracks()if t.GetClass()=='PCB_VIA').SetDrill(300001)
    elif fault=='lock':fp.SetLocked(not fp.IsLocked())
    elif fault=='property':fp.SetValue('silently altered part')
    elif fault=='metadata':
        p=board.GetProperties();p['CEC_FAKE_AUTHORITY']='waived';board.SetProperties(p)
    else:
        zone=pcbnew.ZONE(board);zone.SetIsRuleArea(True);zone.SetLayer(pcbnew.F_Cu)
        outline=zone.Outline();outline.NewOutline()
        for x,y in[(1,1),(1000000,1),(1000000,1000000)]:outline.Append(x,y)
        board.Add(zone)
    candidate=tmp_path/'candidate.kicad_pcb';field._save_field_snapshot(board,candidate)
    assert bulk_receiving.receive(source,candidate)['ok']is False


def test_final_native_conservation_accepts_pose_and_material_preserving_split(tmp_path):
    board,source,fpuid,trackuid,viauid=fixture(tmp_path)
    report=edit_ops.apply(board,[dict(kind='split_tracks',uuids=[trackuid])],identity='safe',deadline=time.monotonic()+8.)
    candidate=tmp_path/'candidate.kicad_pcb';field._save_field_snapshot(board,candidate)
    result=bulk_receiving.receive(source,candidate)
    assert result['ok'],result
    assert bulk_receiving.bulk_partitions(source,candidate,board_hint='synthetic')['ok']
    assert len(report['operations'][0]['added_uuids'])==1


def test_final_partition_receiver_rejects_disconnected_completed_candidate(tmp_path):
    board,source,fpuid,trackuid,viauid=fixture(tmp_path,second_terminal=True)
    edit_ops.apply(board,[dict(kind='transform',uuids=[fpuid],origin_nm=[0,0],delta_nm=[10000000,0],quarter_turns=0)],
                   identity='open',deadline=time.monotonic()+8.)
    candidate=tmp_path/'candidate.kicad_pcb';field._save_field_snapshot(board,candidate)
    assert bulk_receiving.receive(source,candidate)['ok']
    assert not bulk_receiving.bulk_partitions(source,candidate,board_hint='synthetic')['ok']


def test_typed_anchor_can_be_temporarily_removed_and_restored_exactly(tmp_path):
    board,source,fpuid,trackuid,viauid=fixture(tmp_path,second_terminal=True)
    group=pcbnew.PCB_GROUP(board)
    group.SetName('CEC_LOCAL_SUPPLY_ALLOCATION_V1|'+fpuid+'|'+viauid+'|'+trackuid)
    board.Add(group);group.AddItem(next(t for t in board.GetTracks()if edit_ops.uid(t)==trackuid))
    field._save_field_snapshot(board,source);baseline=pcbnew.LoadBoard(str(source))
    edit_ops.apply(board,[dict(kind='remove_copper',uuids=[trackuid])],identity='cut',deadline=time.monotonic()+8.)
    interim=tmp_path/'interim.kicad_pcb';field._save_field_snapshot(board,interim)
    assert bulk_receiving.receive(source,interim)['ok']
    assert not bulk_receiving.bulk_partitions(source,interim,board_hint='synthetic')['ok']
    edit_ops.apply(board,[dict(kind='restore_copper',uuids=[trackuid])],identity='restore',
                   source_board=baseline,deadline=time.monotonic()+8.)
    final=tmp_path/'restored.kicad_pcb';field._save_field_snapshot(board,final)
    result=bulk_receiving.receive(source,final)
    assert result['ok'],result


def test_saved_receiver_rejects_loader_hidden_authorship_mutation(tmp_path):
    board,source,fpuid,trackuid,viauid=fixture(tmp_path)
    pad=next(iter(board.FindFootprintByReference('U_EDIT').Pads()));pad.SetNet(board.FindNet('GND'))
    candidate=tmp_path/'corrupt.kicad_pcb'
    pcbnew.PCB_IO_KICAD_SEXPR().SaveBoard(str(candidate),board)
    result=bulk_receiving.receive(source,candidate)
    assert not result['ok']and 'literal_authored_net'in str(result),result


def test_editor_epoch_change_keeps_private_work_reopenable(tmp_path,monkeypatch):
    wb,source,ids=bare_workbench(tmp_path)
    initial=edits.begin(wb,'synthetic',inspection.sha(source),'Rebuild an entire private functional region')
    monkeypatch.setattr(edits,'code_identity',lambda:{'editor':'new implementation'})
    result=edits.apply(wb,initial['session'],initial['revision'],[dict(kind='split_tracks',uuids=[ids[1]])])
    assert edits.inspect(wb,initial['session'],initial['revision'])['validator_code_changed']
    assert result['revision']!=initial['revision']


def test_observation_cache_distinguishes_editor_validator_source_and_authority_changes(tmp_path,monkeypatch):
    from cec_campaign import identity,execution
    current={'src/cec_campaign/edit_ops.py':'1','scripts/cec_force_current.py':'a'}
    monkeypatch.setattr(identity,'code_identity',lambda:dict(current))
    job={k:'unchanged'for k in('board','source','source_sha256','source_family','footprint_table_sha256','reporting_build')}
    job['authority_inputs']={'policy':'a'};job['environment_identity']={'process':'a'}
    first=execution._cache_path(tmp_path,job,'native_source')
    current['src/cec_campaign/edit_ops.py']='2'
    assert execution._cache_path(tmp_path,job,'native_source')==first
    current['scripts/cec_force_current.py']='b'
    assert execution._cache_path(tmp_path,job,'native_source')!=first
    current['scripts/cec_force_current.py']='a';job['source_sha256']='changed'
    assert execution._cache_path(tmp_path,job,'native_source')!=first
    job['source_sha256']='unchanged';job['authority_inputs']['policy']='b'
    assert execution._cache_path(tmp_path,job,'native_source')!=first


def test_advisory_diagnostics_catch_moved_pad_on_retained_foreign_track(tmp_path):
    from cec_campaign.edit_diagnostics import screen
    board,source,fpuid,trackuid,viauid=fixture(tmp_path)
    foreign=pcbnew.PCB_TRACK(board);foreign.SetNet(board.FindNet('GND'));foreign.SetWidth(300000)
    foreign.SetStart(pcbnew.VECTOR2I(19000000,10000000));foreign.SetEnd(pcbnew.VECTOR2I(21000000,10000000));board.Add(foreign)
    field._save_field_snapshot(board,source);baseline=pcbnew.LoadBoard(str(source))
    board.FindFootprintByReference('U_EDIT').SetPosition(pcbnew.VECTOR2I(20000000,10000000))
    result=screen(baseline,board,deadline=time.monotonic()+8.)
    assert result['complete']and result['all_changed_footprint_pads_included']
    assert any(r['first']['kind']=='pad'and r['second']['owner']==edit_ops.uid(foreign)
               for r in result['groups']['findings']),result
    assert result['advisory_only']and not result['connectivity_checked']


def test_batch_row_and_track_reconstruction_have_no_per_edge_connectivity_gate(tmp_path):
    board,source,fpuid,trackuid,viauid=fixture(tmp_path)
    before=board.FindFootprintByReference('U_EDIT').IsLocked()
    report=edit_ops.apply(board,[dict(kind='align',uuids=[fpuid],axis='x',origin_nm=[20000000,12000000],pitch_nm=2000000),
        dict(kind='track_path',uuid=trackuid,points_nm=[[20000000,12000000],[16000000,12000000],[14000000,10000000]])],
        identity='regional',deadline=time.monotonic()+8.)
    assert report['operation_count']==2 and not report['connectivity_checked']
    assert board.FindFootprintByReference('U_EDIT').IsLocked()==before
    assert len([t for t in board.GetTracks()if t.GetClass()=='PCB_TRACK'])==2


def test_unfinished_frame_reaches_strict_finalization_and_independent_fill_replay(tmp_path):
    board,barrel,source=unfinished(tmp_path)
    private=tmp_path/'private';private.mkdir()
    receipt=frame.write(board,private/'frame.kicad_pcb',time.monotonic()+8.)
    revision=private/'revision.json';revision.write_text(json.dumps(dict(frame=receipt)))
    request=dict(revision_path=str(revision),revision_sha256=inspection.sha(revision),revision='a'*24)
    candidate=tmp_path/'completed.kicad_pcb'
    result=edits.construct(source,candidate,request)
    assert result['complete']and result['strict_saved_snapshot']
    child=pcbnew.LoadBoard(str(candidate))
    assert next(t for t in child.GetTracks()if edit_ops.uid(t)==edit_ops.uid(barrel)).GetNetname()=='FOREIGN'
    proof=bulk_receiving.bulk_fill(source,candidate,board_hint='synthetic')
    assert proof['ok'],proof


def test_private_sessions_can_be_recovered_without_remembering_tokens(tmp_path):
    wb,source,ids=bare_workbench(tmp_path)
    initial=edits.begin(wb,'synthetic',inspection.sha(source),'Rebuild an entire private functional region')
    recovered=edits.sessions(wb)
    assert recovered['total']==1 and recovered['sessions'][0]['session']==initial['session']
    edits.checkout(wb,initial['session'],initial['revision'],initial['revision'],'alternative')
    assert edits.checkout(wb,initial['session'],initial['revision'],initial['revision'],'main')['branch']=='main'


def test_persistent_frame_restores_bound_project_geometry_context(tmp_path):
    board,source,*ids=fixture(tmp_path)
    board=pcbnew.LoadBoard(str(source))
    settings=board.GetDesignSettings();settings.m_MinClearance=371234;board.SetDesignSettings(settings)
    path=tmp_path/'unfinished.kicad_pcb';receipt=frame.write(board,path,time.monotonic()+8.)
    child=frame.read(path,receipt,time.monotonic()+8.,context_board=board)
    assert child.GetDesignSettings().m_MinClearance==371234
    assert frame._text(child,time.monotonic()+8.)==path.read_text()


def test_interrupted_head_publication_recovers_committed_branch_pointer(tmp_path,monkeypatch):
    wb,source,ids=bare_workbench(tmp_path)
    initial=edits.begin(wb,'synthetic',inspection.sha(source),'Rebuild an entire private functional region')
    atomic=edits._atomic
    def interrupt(path,value):
        if Path(path).name=='HEAD.json':raise OSError('simulated power loss before commit')
        return atomic(path,value)
    monkeypatch.setattr(edits,'_atomic',interrupt)
    with pytest.raises(OSError,match='power loss'):
        edits.apply(wb,initial['session'],initial['revision'],[dict(kind='split_tracks',uuids=[ids[1]])])
    monkeypatch.setattr(edits,'_atomic',atomic)
    recovered=edits.inspect(wb,initial['session'])
    assert recovered['revision']==initial['revision']
    assert recovered['branches']['main']==initial['revision']
    assert len(list((wb.workspace/'edits'/initial['session']/'revisions').glob('*/revision.json')))==2


def test_temporary_unused_source_net_persists_only_with_exact_bound_context(tmp_path):
    board,source,fpuid,trackuid,viauid=fixture(tmp_path)
    orphan=pcbnew.PCB_VIA(board);orphan.SetNet(board.FindNet('GND'));orphan.SetWidth(600000);orphan.SetDrill(300000)
    orphan.SetPosition(pcbnew.VECTOR2I(30000000,30000000));board.Add(orphan)
    key=edit_ops.uid(orphan);field._save_field_snapshot(board,source)
    context=pcbnew.LoadBoard(str(source));board=pcbnew.LoadBoard(str(source))
    edit_ops.apply(board,[dict(kind='remove_copper',uuids=[key])],identity='temporary-cut',deadline=time.monotonic()+8.)
    path=tmp_path/'cut.kicad_pcb';receipt=frame.write(board,path,time.monotonic()+8.)
    with pytest.raises(ValueError,match='net_table_changed'):
        frame.read(path,receipt,time.monotonic()+8.)
    reopened=frame.read(path,receipt,time.monotonic()+8.,context_board=context)
    assert reopened.FindNet('GND')is not None
    receipt['net_table']=sorted([*receipt['net_table'],'UNAUTHORIZED_NEW_NET'])
    with pytest.raises(ValueError,match='source_net_context_changed'):
        frame.read(path,receipt,time.monotonic()+8.,context_board=context)


@pytest.mark.parametrize('break_bypass',[False,True])
def test_completed_bypass_receiver_follows_rigid_owner_motion_and_rejects_lost_assignment(tmp_path,break_bypass):
    from test_bypass_pose_receiving import fixture as powered_fixture
    source,candidate,capref=powered_fixture(tmp_path)
    board=pcbnew.LoadBoard(str(candidate))
    for obj in [*board.GetFootprints(),*board.GetTracks()]:obj.Move(pcbnew.VECTOR2I(3000000,2000000))
    if break_bypass:board.FindFootprintByReference(capref).Move(pcbnew.VECTOR2I(10000000,0))
    field._save_field_snapshot(board,candidate)
    proof=bulk_receiving.bulk_bypass(source,candidate,board_hint='synthetic')
    assert proof['ok']is(not break_bypass),proof


@pytest.mark.parametrize('lose_bulk',[False,True])
def test_bypass_receiver_keeps_distinct_obligations_on_the_same_device_pin(tmp_path,lose_bulk):
    board,source,*ids=fixture(tmp_path)
    owner=board.FindFootprintByReference('U_EDIT');owner.SetValue('ESP32-S3-WROOM-1-N16R8')
    next(iter(owner.Pads())).SetNumber('2')
    for ref,value,x in(('C_HF','100nF',11),('C_BULK','10uF',12)):
        fp=pcbnew.FOOTPRINT(board);fp.SetReference(ref);fp.SetValue(value)
        fp.SetFPID(pcbnew.LIB_ID('Capacitor_SMD','C_0603_1608Metric'));board.Add(fp)
        fp.SetPosition(pcbnew.VECTOR2I_MM(x,10))
        for pin,net,y in(('1','A',10),('2','GND',11)):
            pad=pcbnew.PAD(fp);pad.SetNumber(pin);pad.SetNet(board.FindNet(net))
            pad.SetSize(pcbnew.VECTOR2I(500000,500000));pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
            pad.SetLayerSet(pcbnew.PAD.SMDMask());pad.SetPosition(pcbnew.VECTOR2I_MM(x,y));fp.Add(pad)
    field._save_field_snapshot(board,source)
    if lose_bulk:board.FindFootprintByReference('C_BULK').Move(pcbnew.VECTOR2I(10000000,0))
    candidate=tmp_path/'candidate.kicad_pcb';field._save_field_snapshot(board,candidate)
    result=bulk_receiving.bulk_bypass(source,candidate,board_hint='synthetic')
    assert result['ok']is(not lose_bulk),result
    if not lose_bulk:assert result['requirement_count']==result['preserved_assignments']==2


@pytest.mark.parametrize('changed,passes',[(None,True),('opens',False),('errors',False),('exclusions',False),('bool',False)])
def test_grouped_native_result_reports_closure_instead_of_tool_execution(changed,passes):
    from cec_campaign.identity import check_passed
    counts=dict(opens=0,errors=0,exclusions=0,warnings=67)
    if changed=='bool':counts['opens']=False
    elif changed is not None:counts[changed]=1
    record=dict(complete=True,result=dict(ok=True,complete=True,counts=counts))
    assert check_passed(record,'native_candidate')is passes


@pytest.mark.parametrize('target,known,passes',[([16000000,14000000],True,True),
    ([20000000,20000000],True,False),([60000000,60000000],True,False),([16000000,14000000],False,False)])
def test_completed_native_mechanical_gate_receives_moved_courtyards_and_board_bounds(tmp_path,target,known,passes):
    board,source,*ids=fixture(tmp_path)
    def rectangle(parent,layer,lo,hi):
        points=[lo,[hi[0],lo[1]],hi,[lo[0],hi[1]]]
        for a,b in zip(points,points[1:]+points[:1]):
            edge=pcbnew.PCB_SHAPE(parent);edge.SetShape(pcbnew.SHAPE_T_SEGMENT);edge.SetLayer(layer)
            edge.SetStart(pcbnew.VECTOR2I(*a));edge.SetEnd(pcbnew.VECTOR2I(*b));edge.SetWidth(50000)
            parent.Add(edge)
    rectangle(board,pcbnew.Edge_Cuts,[0,0],[50000000,50000000])
    owner=board.FindFootprintByReference('U_EDIT')
    if known:rectangle(owner,pcbnew.F_CrtYd,[9000000,9000000],[11000000,11000000])
    peer=pcbnew.FOOTPRINT(board);peer.SetReference('R_FIXED');board.Add(peer)
    peer.SetPosition(pcbnew.VECTOR2I(20000000,20000000))
    rectangle(peer,pcbnew.F_CrtYd,[19000000,19000000],[21000000,21000000])
    field._save_field_snapshot(board,source)
    owner.SetPosition(pcbnew.VECTOR2I(*target))
    candidate=tmp_path/'candidate.kicad_pcb';field._save_field_snapshot(board,candidate)
    result=bulk_receiving.bulk_mechanical(source,candidate,board_hint='synthetic')
    assert result['ok']is passes,result
    if not known:assert not result['complete']and result['missing_source_or_candidate_courtyards']==['U_EDIT']


def test_registered_bulk_accepts_large_stdio_request_and_large_operation_count(tmp_path):
    from io import StringIO
    from cec_campaign import protocol
    wb, source, ids = bare_workbench(tmp_path)
    initial = edits.begin(wb, "synthetic", inspection.sha(source), "Rip up")
    wb.edit_apply = lambda **args: edits.apply(wb, **args)
    ops = [dict(kind="transform", uuids=[ids[0]], origin_nm=[0, 0],
                delta_nm=[1, 0], quarter_turns=0) for _ in range(1025)]
    messages = [
        dict(jsonrpc="2.0", id=1, method="initialize"),
        dict(jsonrpc="2.0", method="notifications/initialized"),
        dict(jsonrpc="2.0", id=2, method="tools/call", params=dict(name="edit_apply",
             arguments=dict(session=initial["session"], expected_revision=initial["revision"], operations=ops))),
    ]
    lines = [json.dumps(m) for m in messages]
    # Valid JSON-RPC can arrive in a single line exceeding the original one-MiB reader.
    lines[-1] = " " * (1024 * 1024) + lines[-1]
    replies = StringIO()
    protocol.serve(wb, stdin=StringIO("\n".join(lines) + "\n"), stdout=replies)
    result = json.loads(replies.getvalue().splitlines()[-1])["result"]["structuredContent"]
    assert result["ok"] and result["operation_count"] == len(ops)
    assert edits.inspect(wb, initial["session"], limit=10000)["revision"] == result["revision"]
    assert edits.sessions(wb, limit=10000)["sessions"][0]["revision"] == result["revision"]


def test_history_walk_checks_cycles_instead_of_capping_depth(monkeypatch, tmp_path):
    def row(index):
        return dict(revision=str(index), parent=str(index-1) if index else None, operation=[])
    monkeypatch.setattr(edits, "_revision", lambda directory,key: (directory,row(int(key))))
    assert edits._local_vip_history(tmp_path, row(1100)) == []
    monkeypatch.setattr(edits, "_revision", lambda directory,key: (directory,row(2)))
    with pytest.raises(ValueError, match="history_cycle"):
        edits._local_vip_history(tmp_path, row(2))

def test_registered_grid_and_alignment_have_no_fixed_group_size():
    from cec_campaign.geometry import alignment, symmetric_grid

    sites = symmetric_grid(center_nm=[0, 0], rows=48, columns=72, pitch_nm=500000)
    assert len(sites) == 48 * 72
    assert sites[0] == [-x for x in sites[-1]]
    names = [f"C{i}" for i in range(100)]
    parts = [dict(ref=n, uuid=str(i), side="front", rotation_deg=0) for i,n in enumerate(names)]
    rows = alignment(parts, references=names, axis="x", origin_nm=[0,0], pitch_nm=500000)
    assert len(rows) == len(names)
