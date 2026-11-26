"""Bounded two-phase PRIVATE VIP refill authoring, never material admission.

Stage performs the existing guarded constructor. Publish distrusts its saved
cache and rederives Source ownership/process, exact additions/group scope,
canonical fills and NEW-hole guards before literal atomic publication. The
caller retains the stage-receipt digest, independently of the mutable stage.
"""
from __future__ import annotations
import argparse
import json
import math
import os
from pathlib import Path
import shutil
import tempfile
import time

from .identity import require
from . import process_authority as process,local_vip as vip


def _deadline(timeout_s):
    require(type(timeout_s)in(int,float)and math.isfinite(timeout_s)and 0<timeout_s<=8.5,
            'staged_vip_timeout_must_be_positive_at_most_8p5s')
    return time.monotonic()+timeout_s


def _code_identity():
    import cec_force_current as force
    root=Path(__file__).resolve().parent
    return dict(scripts=force._code_identity(),pipeline={p.name:process._hash(p)
        for p in sorted(root.glob('*.py'))})


def _request(source,values,board_hint,expected_source_sha256,input_binding=None):
    import cec_force_current as force
    source=Path(source).resolve(strict=True)
    require(type(expected_source_sha256)is str and len(expected_source_sha256)==64
            and process._hash(source)==expected_source_sha256,'staged_vip_expected_Source_hash_required')
    rows=list(vip.rows(values).values())
    require(rows and len({r['group_uuid']for r in rows})==1,'staged_vip_one_nonempty_typed_scope_required')
    require(type(board_hint)is str and board_hint,'staged_vip_explicit_board_identity_required')
    if input_binding is not None:
        require(type(input_binding)is dict and set(input_binding)=={'path','sha256'},
                'staged_vip_exact_caller_input_binding_required')
        input_binding=dict(path=str(Path(input_binding['path']).resolve(strict=True)),sha256=input_binding['sha256'])
        require(process._hash(input_binding['path'])==input_binding['sha256'],'staged_vip_caller_input_changed')
    return dict(source=process.pin(source),rows=rows,board_hint=board_hint,
                source_family=force._family(source,board_hint),input_binding=input_binding)


def _tick(request,code,deadline):
    import cec_force_current as force
    process._validate_pin(request['source'])
    require(force._family(Path(request['source']['path']),request['board_hint'])==request['source_family'],
            'staged_vip_Source_family_epoch_changed')
    require(_code_identity()==code,'staged_vip_code_epoch_changed')
    if request['input_binding']is not None:
        binding=request['input_binding'];require(process._hash(binding['path'])==binding['sha256'],
            'staged_vip_caller_input_changed')
    require(time.monotonic()<deadline,'staged_vip_phase_deadline')


def _restore_companions(source,saved,binding):
    for suffix,digest in binding['companions'].items():
        target=saved.with_suffix(suffix)
        if digest is not None:shutil.copyfile(source.with_suffix(suffix),target)
        elif target.exists():target.unlink()
    require(process.pin(saved)['companions']==binding['companions'],'staged_vip_exact_Source_companions_required')


def stage(source,values,directory,*,board_hint,expected_source_sha256,input_binding=None,timeout_s=8.5):
    """Atomically save constructor material, NOT a publish/current approval."""
    from . import via_refill_frame as original
    import cec_force_current as force,cec_field_coupling as field
    deadline=_deadline(timeout_s);code=_code_identity()
    request=_request(source,values,board_hint,expected_source_sha256,input_binding)
    source=Path(request['source']['path']);directory=Path(directory).resolve()
    require(not directory.exists(),'staged_vip_fresh_work_directory_required')
    board,construction=original.construct(source,request['rows'],board_hint=board_hint,deadline=deadline)
    with tempfile.TemporaryDirectory(prefix='cec-staged-VIP-',dir=directory.parent)as temporary:
        staging=Path(temporary)/'frame';saved=force._copy_family(source,staging)
        field._save_field_snapshot(board,saved);_restore_companions(source,saved,request['source'])
        pin=process.pin(saved);pin['path']=str(directory/source.name)
        receipt=dict(schema=1,scope='PRIVATE_STAGED_VIP_REFILL_MATERIAL_ONLY',request=request,
            code_identity=code,snapshot=pin,construction=construction,
            strict_locality_received=False,current_qualified=False,release_authority=False)
        text=json.dumps(receipt,sort_keys=True,indent=2,allow_nan=False)+'\n'
        (staging/'stage.json').write_text(text)
        _tick(request,code,deadline)
        require(not directory.exists(),'staged_vip_fresh_work_directory_required');os.rename(staging,directory)
    return dict(stage_directory=str(directory),stage_receipt_sha256=process._hash(directory/'stage.json'),
                source=request['source'],snapshot=pin,complete=True,release_authority=False)


def _metadata(root,nodes):
    import cec_copper_echo as syntax
    identities={id(n)for n in nodes.values()}
    return syntax._freeze([n for n in root if id(n)not in identities])


def _members(node):
    fields=process._field(node,'members')
    require(len(fields)==1,'staged_vip_exact_group_members_required')
    result=[json.loads(v)if v.startswith('"')else v for v in fields[0][1:]]
    require(len(result)==len(set(result)),'staged_vip_duplicate_scope_member')
    return set(result)


def _literal_material(source,board,rows):
    """Patch exact Source spans; never rescan every pour vertex for UUIDs.

    Scope/process/new-hole verification surrounds this writer. It only emits
    typed new vias, the exact group's membership and derived zone fills;
    every other Source byte is retained. Full saved native scope is rechecked.
    """
    import pcbnew as p
    import cec_source_retaining_ses_import as text_io
    import cec_source_literal_additions as literal
    original=text_io.raw_text(source);spans=text_io.inventory(original)
    incoming={r['uuid']for r in rows};group_id=rows[0]['group_uuid']
    additions=[];replacements={}
    def native(item):
        writer=p.PCB_IO_KICAD_SEXPR();writer.Format(item)
        return writer.GetStringOutput(True)
    for zone in board.Zones():
        if zone.GetIsRuleArea():continue
        uid=vip.uid(zone);require(uid in spans,'staged_vip_Source_zone_missing')
        a,b=spans[uid];replacements[uid]=text_io.replace_fills(original[a:b],native(zone))
    group=next(g for g in board.Groups()if vip.uid(g)==group_id)
    rendered=native(group)
    if group_id in spans:
        a,b=spans[group_id];old=original[a:b]
        (x,y),before,_=literal._members(old);_,after,tokens=literal._members(rendered)
        require(set(after)==set(before)|incoming,'staged_vip_literal_exact_scope_union_required')
        end=text_io.children(old[x:y],root_end=True)
        extension=''.join('\n\t\t'+tokens[u]for u in sorted(incoming-set(before)))
        replacements[group_id]=old[:x]+old[x:x+end]+extension+old[x+end:]
    else:additions.append(rendered)
    vias={vip.uid(t):t for t in board.GetTracks()if vip.uid(t)in incoming}
    require(set(vias)==incoming,'staged_vip_literal_exact_new_vias_required')
    additions.extend(native(vias[u])for u in sorted(incoming))
    result=original
    for uid,value in sorted(replacements.items(),key=lambda row:spans[row[0]][0],reverse=True):
        a,b=spans[uid];result=result[:a]+value+result[b:]
    end=text_io.children(result,root_end=True)
    return result[:end]+'\n'+'\n'.join(additions)+'\n'+result[end:]


def _verify_scope(source,saved,request):
    """Rederive exact native Source delta; no annotations authorize objects."""
    import pcbnew as p
    import cec_additive_route_receiving as literal,cec_copper_echo as syntax
    import cec_ordinary_route_receiving as ordinary
    from . import bulk_receiving as bulk
    context=vip._context(source);old=context['board'];new=p.LoadBoard(str(saved))
    source_root,sn=bulk._native_nodes(old);candidate_root,cn=bulk._native_nodes(new)
    raw_root,raw_nodes=literal._nodes(saved)
    require(set(raw_nodes)==set(cn),'staged_vip_literal_native_inventory_changed')
    require(_metadata(source_root,sn)==_metadata(candidate_root,cn)
            and _metadata(raw_root,raw_nodes)==_metadata(candidate_root,cn),
            'staged_vip_Source_root_metadata_changed')
    require(not set(sn)-set(cn),'staged_vip_Source_object_retired')
    rows=request['rows'];incoming={r['uuid']for r in rows};group_id=rows[0]['group_uuid']
    require(set(cn)-set(sn)==incoming|({group_id}if group_id not in sn else set()),
            'staged_vip_only_explicit_vias_and_scope_group_allowed')
    eligible=ordinary.eligible_nets(old,source,request['board_hint'])
    require(all(r['net']in eligible for r in rows),'staged_vip_Source_net_not_positively_ordinary')
    for key,node in sn.items():
        if node[0]=='zone':
            require(process._without(node,{'filled_polygon','fill_segments'})==
                    process._without(cn[key],{'filled_polygon','fill_segments'}),'staged_vip_static_zone_changed')
        elif key==group_id:
            require(process._without(node,{'members'})==process._without(cn[key],{'members'})
                    ==process._without(raw_nodes[key],{'members'}),'staged_vip_Source_group_metadata_changed')
        else:require(syntax._freeze(node)==syntax._freeze(cn[key]),'staged_vip_unowned_Source_object_changed')
    import cec_existing_local_pofv_pad_rule as legacy
    group=raw_nodes[group_id]
    if group_id not in sn:
        require(len(group)==4 and group[0]=='group'and json.loads(group[1])==legacy.GROUP
                and {q[0]for q in group[2:]}=={'uuid','members'},'staged_vip_new_group_metadata_changed')
    inherited=_members(sn[group_id])if group_id in sn else set()
    require(_members(group)==inherited|incoming,'staged_vip_exact_scope_union_required')
    process._literal_process(source,sn);process._literal_process(saved,cn)
    witnesses,matches=vip.verify(source,old,new,sn,cn,rows,
        dict(kind='registered',property='CEC_FAB_PROFILE',value=context['profile']))
    require(set(witnesses)==incoming,'staged_vip_exact_typed_witness_inventory_required')
    import cec_route_dimensions as dimensions
    return new,dict(explicit_factory_vip_matches=matches,exact_Source_nonpatch_objects_preserved=True,
        source_native_board_floors_mm=dimensions.board_limits(old))


def publish(source,values,directory,destination,*,board_hint,expected_source_sha256,
            stage_receipt_sha256,input_binding=None,timeout_s=8.5):
    """Verified literal publication; full saved receivers remain mandatory."""
    import pcbnew as p
    import cec_force_current as force,cec_zone_fill as fill
    import cec_native_frozen_zone_access as frozen
    import cec_signal_via_clearance_window as windows
    import cec_source_retaining_ses_import as text_io
    import cec_route_dimensions as dimensions
    from cec_native_items import discard_items
    deadline=_deadline(timeout_s);code=_code_identity()
    request=_request(source,values,board_hint,expected_source_sha256,input_binding)
    source=Path(request['source']['path']);directory=Path(directory).resolve(strict=True)
    destination=Path(destination).resolve();require(not destination.exists(),'staged_vip_fresh_output_required')
    receipt_path=directory/'stage.json'
    require(type(stage_receipt_sha256)is str and process._hash(receipt_path)==stage_receipt_sha256,
            'staged_vip_caller_pinned_stage_receipt_required')
    receipt=json.loads(receipt_path.read_text())
    require(receipt['schema']==1 and receipt['request']==request and receipt['code_identity']==code,
            'staged_vip_request_Source_or_code_epoch_changed')
    saved=directory/source.name
    require(receipt['snapshot']['path']==str(saved),'staged_vip_exact_saved_stage_path_required')
    process._validate_pin(receipt['snapshot'],saved)
    require(receipt['snapshot']['companions']==request['source']['companions'],
            'staged_vip_stage_companions_not_Source')
    board,scope=_verify_scope(source,saved,request)
    limits=dimensions.source_board_limits(board,source)
    for key,value in scope['source_native_board_floors_mm'].items():limits[key]=max(limits[key],value)
    windows._install_Source_floors(board,limits)
    before=frozen._zones(board)
    replay=fill.compile_selected(board,[z for z in board.Zones()if not z.GetIsRuleArea()],
        timeout_s=max(.001,min(7.,deadline-time.monotonic())),initialize_selected=True)
    require(replay['stable']and before==frozen._zones(board),'staged_vip_native_cache_not_canonical')
    board.SetFileName(str(source))
    discard_items(board,[t for t in board.GetTracks()if vip.uid(t)in{r['uuid']for r in request['rows']}])
    # Source companions and raw cache were independently checked above. The
    # incoming holes are ABSENT here; no existing-hole exception is supplied.
    with frozen.frozen(board,saved,timeout_s=max(.001,min(7.,deadline-time.monotonic()))):
        reconstructed=vip.construct(source,board,request['rows'],deadline=deadline)
    material=_literal_material(source,board,request['rows'])
    with tempfile.TemporaryDirectory(prefix='cec-staged-VIP-publish-',dir=destination.parent)as temporary:
        staging=Path(temporary)/'frame';target=force._copy_family(source,staging)
        text_io.write_raw(target,material)
        # Validate the literal saved result as well as the untrusted stage.
        _verify_scope(source,target,request)
        candidate=process.pin(target);candidate['path']=str(destination/source.name)
        result=dict(schema=1,scope='PRIVATE_WHOLE_NATIVE_REFILL_AUTHORING_ONLY',source=request['source'],
            candidate=candidate,stage_receipt_sha256=stage_receipt_sha256,code_identity=code,
            verified_scope=scope,canonical_native_replay=replay,actual_new_hole_construction=reconstructed,
            actual_all_layer_new_hole_guards_pass=True,existing_hole_exemption_used=False,
            complete=True,strict_local_window_received=False,geometry_or_connectivity_accepted=False,
            routing_admitted=False,current_qualified=False,release_authority=False,
            all_power_material_current_and_return_gates_still_required=True,
            independent_saved_DRC_partitions_process_material_and_craft_receiving_required=True)
        (staging/'construction.json').write_text(json.dumps(result,indent=2,allow_nan=False)+'\n')
        process._validate_pin(receipt['snapshot']);require(process._hash(receipt_path)==stage_receipt_sha256,
            'staged_vip_stage_receipt_changed_during_publication')
        _tick(request,code,deadline);require(not destination.exists(),'staged_vip_fresh_output_required')
        os.rename(staging,destination)
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('phase',choices=['stage','publish'])
    parser.add_argument('intent',type=Path);parser.add_argument('work',type=Path)
    parser.add_argument('--stage-receipt-sha256');parser.add_argument('--output',type=Path)
    args=parser.parse_args();intent_path=args.intent.resolve(strict=True);intent_sha=process._hash(intent_path)
    intent=json.loads(intent_path.read_text());require(type(intent.get('schema'))is int and intent['schema']==1,'staged_vip_CLI_schema_required')
    require(process._hash(intent_path)==intent_sha,'staged_vip_CLI_intent_changed_while_reading')
    source=Path(intent['source']['path']).resolve(strict=True);rows=intent['factory_vip_intents']
    kwargs=dict(board_hint=intent['board_hint'],expected_source_sha256=intent['source']['sha256'],
        input_binding=dict(path=str(intent_path),sha256=intent_sha))
    # The request is entirely parameterized; unknown annotation fields grant
    # no current/material/manufacturing authority.
    if args.phase=='stage':result=stage(source,rows,args.work,**kwargs)
    else:
        require(args.stage_receipt_sha256 is not None,'staged_vip_CLI_publish_receipt_pin_required')
        result=publish(source,rows,args.work,args.output or Path(intent['output']),
            stage_receipt_sha256=args.stage_receipt_sha256,**kwargs)
    print(json.dumps(dict(phase=args.phase,**{k:v for k,v in result.items()if k in
        ('stage_directory','stage_receipt_sha256','snapshot','candidate','complete','release_authority')})))


if __name__=='__main__':main()
