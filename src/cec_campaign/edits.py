"""Durable private transactions over the workbench's exact source intake.

HEAD publication is atomic. Revisions and baselines are never overwritten;
failed batches leave HEAD unchanged. Editing is independent of validator code
epochs. Each finalized candidate gets a fresh, code-bound workbench job and
the normal independent validation, plotting and review selection surfaces.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
import uuid

from .identity import require, digest, family, code_identity, inspection
from .native import _native
from . import edit_ops


def _read(path):
    return json.loads(Path(path).read_text())


def _atomic(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    raw=json.dumps(value,sort_keys=True,indent=2,allow_nan=False)+'\n'
    with tempfile.NamedTemporaryFile(mode='w',dir=path.parent,delete=False)as out:
        temporary=Path(out.name);out.write(raw);out.flush();os.fsync(out.fileno())
    os.replace(temporary,path)
    fd=os.open(str(path.parent),os.O_DIRECTORY)
    try:os.fsync(fd)
    finally:os.close(fd)


def _token(value):
    require(type(value)is str and re.fullmatch(r'[a-f0-9]{24}',value),
            'exact_private_edit_token_required')
    return value


@contextmanager
def _locked(workbench,session):
    directory=workbench.workspace/'edits'/_token(session)
    require((directory/'session.json').is_file(),'unknown_private_edit_session')
    with (directory/'.lock').open('a')as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        manifest=_read(directory/'session.json')
        require(manifest['source_receipt_sha256']==workbench.manifest['source_receipt_sha256'],
                'edit_session_checkpoint_changed')
        require(inspection.sha(manifest['source'])==manifest['source_sha256']
                and family(manifest['source'])==manifest['source_family'],
                'edit_source_geometry_or_companions_changed')
        baseline=directory/'baseline'/Path(manifest['source']).name
        require(family(baseline)==manifest['source_family'],'private_immutable_baseline_changed')
        head=_read(directory/'HEAD.json');branches=_read(directory/'branches.json')
        # HEAD is the transaction commit point. A crash after publishing a
        # branch hint but before HEAD must not advance the working state.
        # Keep any complete orphan revision for inspection, and repair only
        # the current branch hint to the committed HEAD under this lock.
        if branches.get(head['branch'])!=head['revision']:
            _revision(directory,head['revision'])
            branches[head['branch']]=head['revision'];_atomic(directory/'branches.json',branches)
        yield directory,manifest,head


def _revision(directory,key):
    revision=directory/'revisions'/_token(key)
    record=_read(revision/'revision.json')
    require(record['revision']==key and digest({k:v for k,v in record.items()if k!='revision'})[:24]==key,
            'private_revision_manifest_changed')
    require(inspection.sha(revision/'frame.kicad_pcb')==record['frame']['sha256'],
            'private_revision_native_bytes_changed')
    return revision,record


def _head(directory,expected):
    head=_read(directory/'HEAD.json')
    require(head['revision']==expected,'private_edit_head_changed_refresh_before_writing')
    return head


def _local_vip_history(directory,record):
    """Read explicit intent from hash-verified durable operations, never groups."""
    scoped={};cursor=record
    visited = set()
    while True:
        require(cursor["revision"] not in visited, "private_revision_history_cycle")
        visited.add(cursor["revision"])
        operations=cursor['operation']if type(cursor['operation'])is list else[]
        for operation in operations:
            if operation.get('kind')=='local_pofv_vias':
                for row in operation['vias']:
                    require(row['uuid']not in scoped,'duplicate_durable_local_vip_intent')
                    scoped[row['uuid']]=row
        if cursor['parent']is None:return list(scoped.values())
        _,cursor=_revision(directory,cursor['parent'])


def local_vip_request(request):
    """Replay typed requests from actual durable history, not output receipts."""
    if 'local_pofv_vias'not in request:return []
    from . import local_vip
    path=Path(request['revision_path'])
    require(inspection.sha(path)==request['revision_sha256'],'finalized_revision_changed')
    directory=path.parents[2];revision,record=_revision(directory,request['revision'])
    require((revision/'revision.json').resolve()==path.resolve(),'local_vip_exact_durable_revision_required')
    history=_local_vip_history(directory,record)
    require(local_vip.rows(request['local_pofv_vias'])==local_vip.rows(history),
            'local_vip_request_must_equal_explicit_durable_history')
    return history


def _publish(directory,board,*,parent,operation,report,deadline):
    import cec_native_construction_frame as frame
    revisions=directory/'revisions';revisions.mkdir(exist_ok=True)
    scratch=Path(tempfile.mkdtemp(prefix='.pending-',dir=revisions))
    try:
        saved=frame.write(board,scratch/'frame.kicad_pcb',deadline)
        # Reopen the actual written bytes before publishing the revision.
        frame.read(scratch/'frame.kicad_pcb',saved,deadline,context_board=board)
        value=dict(schema=1,parent=parent,operation=operation,report=report,frame=saved,
                   editor_code_identity=code_identity(),created_ns=time.time_ns())
        key=digest(value)[:24];value['revision']=key
        _atomic(scratch/'revision.json',value)
        for p in scratch.iterdir():
            with p.open('rb')as stream:os.fsync(stream.fileno())
        os.rename(scratch,revisions/key)
        return key,value
    finally:
        if scratch.exists():shutil.rmtree(scratch)


def begin(workbench,board,expected_source_sha256,intent):
    require(type(intent)is str and bool(intent.strip()),'explicit_bulk_edit_intent_required')
    row=workbench._row(board)
    require(row['sha256']==expected_source_sha256,'exact_expected_checkpoint_sha_required')
    started=time.monotonic();deadline=float("inf")
    # Intake/classification is performed ONCE, not for each geometry nudge.
    token=workbench._make_job(board,dict(kind='bulk_edit_intake',intent=intent))
    binding=_read(workbench.workspace/token/'job.json')
    key=uuid.uuid4().hex[:24];directory=workbench.workspace/'edits'/key
    directory.mkdir(parents=True);baseline=directory/'baseline';baseline.mkdir()
    for name in binding['source_family']:
        shutil.copy2(Path(binding['source']).parent/name,baseline/name)
    pcbnew,quiet=_native();native=pcbnew.LoadBoard(str(baseline/Path(binding['source']).name))
    manifest=dict(schema=1,session=key,intent=intent,board=board,
                  source=binding['source'],source_sha256=expected_source_sha256,
                  source_family=binding['source_family'],
                  source_receipt_sha256=binding['source_receipt_sha256'],
                  binding=binding,created_ns=time.time_ns(),release_authority=False)
    revision,record=_publish(directory,native,parent=None,operation=dict(kind='intake'),
                             report=dict(edit_integrity_ok=True),deadline=deadline)
    _atomic(directory/'session.json',manifest)
    _atomic(directory/'HEAD.json',dict(revision=revision,branch='main'))
    _atomic(directory/'branches.json',dict(main=revision))
    return dict(ok=True,session=key,revision=revision,private_board=str(directory/'revisions'/revision/'frame.kicad_pcb'),
                elapsed_s=round(time.monotonic()-started,6),source_modified=False,
                edit_integrity_ok=True,unfinished=True,release_authority=False)


def apply(workbench,session,expected_revision,operations):
    started=time.monotonic();deadline=float("inf")
    with _locked(workbench,session)as(directory,manifest,head):
        _head(directory,expected_revision)
        path,record=_revision(directory,head['revision'])
        import cec_native_construction_frame as frame
        pcbnew,quiet=_native()
        source_board=pcbnew.LoadBoard(str(directory/'baseline'/Path(manifest['source']).name))
        board=frame.read(path/'frame.kicad_pcb',record['frame'],deadline,context_board=source_board)
        report=edit_ops.apply(board,operations,identity=session+':'+head['revision']+':'+digest(operations),
                              deadline=deadline,source_board=source_board,
                              prior_local_pofv_vias=(_local_vip_history(directory,record)
                                  if any(isinstance(op,dict) and op.get('kind')=='local_pofv_vias' for op in operations) else None))
        key,record=_publish(directory,board,parent=head['revision'],operation=operations,
                            report=report,deadline=deadline)
        branches=_read(directory/'branches.json');branches[head['branch']]=key
        _atomic(directory/'branches.json',branches)
        # HEAD is the commit point. An interrupted pre-publication may leave an
        # orphan immutable revision, never a half-written working board.
        _atomic(directory/'HEAD.json',dict(revision=key,branch=head['branch']))
        return dict(ok=True,session=session,revision=key,parent_revision=head['revision'],
                    private_board=str(directory/'revisions'/key/'frame.kicad_pcb'),
                    elapsed_s=round(time.monotonic()-started,6),**report,unfinished=True)


def checkout(workbench,session,expected_revision,revision,branch=None):
    with _locked(workbench,session)as(directory,manifest,head):
        _head(directory,expected_revision);_revision(directory,revision)
        branches=_read(directory/'branches.json')
        if branch is not None:
            require(type(branch)is str and re.fullmatch(r'[A-Za-z0-9_-]{1,64}',branch),
                    'literal_private_branch_name_required')
            require(branch not in branches or branches[branch]==revision,
                    'existing_branch_requires_its_exact_revision')
        branch=branch or head['branch'];branches[branch]=revision
        _atomic(directory/'branches.json',branches)
        _atomic(directory/'HEAD.json',dict(branch=branch,revision=revision))
        return dict(ok=True,session=session,revision=revision,branch=branch,
                    rollback_or_branch_only=True,unfinished=True,release_authority=False)


def sessions(workbench,offset=0,limit=32):
    require(type(offset)is int and offset>=0 and type(limit)is int and limit>=1,
            'positive_private_session_page_required')
    paths=sorted((workbench.workspace/'edits').glob('*/session.json'),
                 key=lambda p:p.stat().st_mtime_ns,reverse=True)
    rows=[]
    for path in paths[offset:offset+limit]:
        manifest=_read(path);head=_read(path.with_name('HEAD.json'))
        rows.append(dict(session=manifest['session'],board=manifest['board'],intent=manifest['intent'],
                         source_sha256=manifest['source_sha256'],**head))
    return dict(ok=True,total=len(paths),sessions=rows,
                next_offset=offset+limit if offset+limit<len(paths)else None,release_authority=False)


def inspect(workbench,session,revision=None,offset=0,limit=64):
    require(type(offset)is int and offset>=0 and type(limit)is int and limit>=1,
            'positive_private_inspection_page_required')
    started=time.monotonic()
    with _locked(workbench,session)as(directory,manifest,head):
        path,record=_revision(directory,revision or head['revision'])
        import cec_native_construction_frame as frame
        pcbnew,quiet=_native();context=pcbnew.LoadBoard(str(directory/'baseline'/Path(manifest['source']).name))
        board=frame.read(path/'frame.kicad_pcb',record['frame'],float('inf'),context_board=context)
        items=[]
        for fp in board.GetFootprints():
            items.append(dict(kind='FOOTPRINT',uuid=edit_ops.uid(fp),reference=fp.GetReference(),
                              at_nm=list(fp.GetPosition()),rotation_deg=fp.GetOrientationDegrees(),
                              locked=bool(fp.IsLocked()),pads=[dict(pin=p.GetNumber(),net=p.GetNetname(),
                                  at_nm=list(p.GetPosition()),uuid=edit_ops.uid(p))for p in fp.Pads()]))
        for obj in [*board.GetTracks(),*board.Zones()]:
            row=dict(kind=obj.GetClass(),uuid=edit_ops.uid(obj),net=obj.GetNetname(),locked=bool(obj.IsLocked()))
            if obj.GetClass()in('PCB_TRACK','PCB_ARC'):
                row.update(start_nm=list(obj.GetStart()),end_nm=list(obj.GetEnd()),width_nm=obj.GetWidth(),
                           layer=board.GetLayerName(obj.GetLayer()))
            elif obj.GetClass()=='PCB_VIA':row.update(at_nm=list(obj.GetPosition()),drill_nm=obj.GetDrillValue())
            else:row.update(rule_area=bool(obj.GetIsRuleArea()),layers=[board.GetLayerName(l)for l in obj.GetLayerSet().Seq()])
            items.append(row)
        for obj in board.GetDrawings():
            if obj.GetLayer()!=pcbnew.Edge_Cuts:continue
            row=dict(kind=obj.GetClass(),uuid=edit_ops.uid(obj),layer='Edge.Cuts',
                     locked=bool(obj.IsLocked()))
            if obj.GetClass()=='PCB_SHAPE':
                row.update(shape=int(obj.GetShape()),start_nm=list(obj.GetStart()),
                           end_nm=list(obj.GetEnd()),width_nm=obj.GetWidth())
                if obj.GetShape()==pcbnew.SHAPE_T_ARC:row['mid_nm']=list(obj.GetArcMid())
            items.append(row)
        return dict(ok=True,session=session,revision=record['revision'],head=head,
                    parent_revision=record['parent'],intent=manifest['intent'],
                    last_operation=record['operation'],
                    branches=_read(directory/'branches.json'),total=len(items),items=items[offset:offset+limit],
                    next_offset=offset+limit if offset+limit<len(items)else None,
                    private_board=str(path/'frame.kicad_pcb'),edit_integrity_ok=True,
                    validator_code_changed=record['editor_code_identity']!=code_identity(),
                    connectivity_checked=False,drc_checked=False,unfinished=True,release_authority=False)


def finalize(workbench,session,expected_revision):
    """Freeze a revision for an independently checked workbench candidate.

    Refill happens in a killable worker, never as an edit acceptance gate.
    New validator code yields a new job; all existing edit history survives.
    """
    from .authority import inputs,environment_identity
    from cec_native_library_context import authority
    with _locked(workbench,session)as(directory,manifest,head):
        _head(directory,expected_revision);path,record=_revision(directory,expected_revision)
        original=manifest['binding']
        require(inputs(manifest['source'],manifest['board'])==original['authority_inputs'],
                'edit_source_semantic_or_selected_assembly_input_changed')
        require(environment_identity()==original['environment_identity'],'edit_policy_environment_changed')
        require(digest(authority(original['source'],original['footprint_table']))==digest(original['library_identity']),
                'edit_source_native_library_changed')
        request=dict(kind='bulk_edit',intent=manifest['intent'],session=session,
                     revision=expected_revision,revision_path=str(path/'revision.json'),
                     revision_sha256=inspection.sha(path/'revision.json'),operations=[])
        # Explicit typed VIP requests survive durable revisions/checkout.
        # Merely naming a native group never supplies this authority.
        scoped=_local_vip_history(directory,record)
        if scoped:request['local_pofv_vias']=scoped
        # The original baseline is fixed even if another review child is later
        # selected in this workspace. Never silently rebase an edit session.
        require(workbench._row(manifest['board'])['sha256']==manifest['source_sha256'],
                'edit_review_parent_changed_explicit_new_session_required')
        token=workbench._make_job(manifest['board'],request)
        jobpath,data=workbench._job(token)
        workbench.journal.begin(token,manifest['board'],manifest['source_sha256'],data['code_identity'],request)
        result=workbench._run(token,'construct')
        finalizations=directory/'finalizations.json'
        old=_read(finalizations)if finalizations.exists()else[]
        if not any(r['job']==token for r in old):
            old.append(dict(revision=expected_revision,job=token,created_ns=time.time_ns(),
                            validation_code_identity=data['code_identity']))
            _atomic(finalizations,old)
        return dict(ok=result.get('complete')is True or result.get('status')in('running','waiting_for_receiver_slot'),
                    session=session,revision=expected_revision,job=token,
                    construction=result,next_action='validate',selected=False,release_authority=False)


def diagnose(workbench,session,revision=None,limit=64):
    """Advisory native geometry, including ALL changed pads, not via seats alone."""
    require(type(limit)is int and limit>=1,'positive_diagnostics_page_required')
    with _locked(workbench,session)as(directory,manifest,head):
        path,record=_revision(directory,revision or head['revision'])
        import cec_native_construction_frame as frame
        from .edit_diagnostics import screen
        deadline=float("inf")
        pcbnew,quiet=_native();baseline=pcbnew.LoadBoard(str(directory/'baseline'/Path(manifest['source']).name))
        board=frame.read(path/'frame.kicad_pcb',record['frame'],deadline,context_board=baseline)
        result=screen(baseline,board,deadline=deadline,limit=limit)
        _atomic(path/'diagnostics.json',result)
        return dict(ok=True,session=session,revision=record['revision'],diagnostics=result,
                    unfinished=True,release_authority=False)


def construct(source,candidate,request):
    """Explicit refill, strict saved snapshot and immutable final artifact."""
    started=time.monotonic();deadline=float("inf")
    revision_path=Path(request['revision_path'])
    require(inspection.sha(revision_path)==request['revision_sha256'],'finalized_revision_changed')
    revision=_read(revision_path)
    typed_scope=local_vip_request(request)
    import cec_native_construction_frame as frame
    import cec_field_coupling as field
    from . import fill_plan
    pcbnew,quiet=_native()
    context=pcbnew.LoadBoard(str(source))
    board=frame.read(revision_path.parent/'frame.kicad_pcb',revision['frame'],deadline,context_board=context)
    temporary=Path(candidate).with_name('.bulk-finalize.kicad_pcb')
    try:
        board,fill=fill_plan.completed(source,board,temporary,deadline)
        require(time.monotonic()<deadline,'bulk_finalize_deadline')
        os.replace(temporary,candidate)
    finally:
        if temporary.exists():temporary.unlink()
    live={str(q.m_Uuid.AsString())for q in board.GetTracks()}
    scoped=[row for row in typed_scope if row['uuid']in live]
    return dict(ok=True,complete=True,transaction_kind='bulk_edit',
                revision=request['revision'],changes=[],fill=fill,
                local_pofv_vias=scoped,
                elapsed_s=round(time.monotonic()-started,6),strict_saved_snapshot=True,
                independent_receiving_required=True,release_authority=False)
