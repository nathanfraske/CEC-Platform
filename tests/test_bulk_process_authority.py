"""Generic pinned ancestry: actual native material, no class/rating waivers."""
from copy import deepcopy
import json
from pathlib import Path

import pcbnew as p
import pytest
import cec_additive_route_receiving as literal
import cec_copper_echo as syntax
import cec_fab_profile as fab
from cec_native_items import create_empty_board
from cec_campaign import bulk_receiving as bulk,process_authority as authority


def _save(board,path):
    name=board.GetFileName();p.PCB_IO_KICAD_SEXPR().SaveBoard(str(path),board);board.SetFileName(name)
    path.with_suffix('.kicad_pro').write_text('{}')
    path.with_suffix('.kicad_dru').write_text('(version 1)\n')
    path.with_suffix('.kicad_prl').write_text('{}')


def fixture(tmp_path):
    board=create_empty_board();board.SetCopperLayerCount(6)
    props=board.GetProperties()
    for key,value in fab.board_properties('jlcpcb_6l_pofv_signal').items():props[key]=value
    board.SetProperties(props)
    for name in ('RETURN','SUPPLY'):board.Add(p.NETINFO_ITEM(board,name))
    for ref,name,x in (('arbitrary-A','RETURN',4),('arbitrary-B','SUPPLY',10)):
        fp=p.FOOTPRINT(board);fp.SetReference(ref);board.Add(fp);fp.SetPosition(p.VECTOR2I(x*1000000,4000000))
        pad=p.PAD(fp);pad.SetNumber('arbitrary-pin');pad.SetAttribute(p.PAD_ATTRIB_SMD);pad.SetLayerSet(p.PAD.SMDMask());pad.SetShape(p.PAD_SHAPE_RECT)
        pad.SetSize(p.VECTOR2I(1600000,1600000));pad.SetPosition(fp.GetPosition());pad.SetNet(board.FindNet(name));fp.Add(pad)
    for a,b in [((0,0),(14000000,0)),((14000000,0),(14000000,10000000)),((14000000,10000000),(0,10000000)),((0,10000000),(0,0))]:
        edge=p.PCB_SHAPE(board);edge.SetShape(p.SHAPE_T_SEGMENT);edge.SetLayer(p.Edge_Cuts);edge.SetWidth(50000);edge.SetStart(p.VECTOR2I(*a));edge.SetEnd(p.VECTOR2I(*b));board.Add(edge)
    source=tmp_path/'source.kicad_pcb';_save(board,source)
    # Declare a complete actual native vendor stackup, not a profile hint.
    root,_=literal._nodes(source);setup=next(n for n in root[1:] if isinstance(n,list) and n[0]=='setup')
    setup[:]=[r for r in setup if not(isinstance(r,list) and r and r[0]=='stackup')]
    setup.insert(1,syntax._parse(syntax._TOKEN.findall(fab.stackup_text('jlcpcb_6l_pofv_signal'))))
    source.write_text(literal._render(root)+'\n')
    board=p.LoadBoard(str(source));via=p.PCB_VIA(board);via.SetPosition(p.VECTOR2I(4000000,4000000));via.SetWidth(800000);via.SetDrill(400000)
    via.SetViaType(p.VIATYPE_THROUGH);via.SetLayerPair(p.F_Cu,p.B_Cu);via.SetNet(board.FindNet('RETURN'));board.Add(via)
    zone=p.ZONE(board);zone.SetNet(board.FindNet('RETURN'));zone.SetLayer(board.GetLayerID('In1.Cu'));zone.SetZoneName('actual-process')
    zone.SetLocalClearance(200000);zone.SetMinThickness(200000);zone.SetPadConnection(p.ZONE_CONNECTION_FULL)
    zone.Outline().NewOutline()
    for x,y in ((1000000,1000000),(13000000,1000000),(13000000,9000000),(1000000,9000000)):zone.Outline().Append(x,y)
    board.Add(zone);donor=tmp_path/'donor.kicad_pcb';_save(board,donor)
    # Fresh source has no via/zone. Candidate uses a different net/layer only
    # under explicit intent, with exact same full native material process.
    child=p.LoadBoard(str(source));newvia=via.Duplicate();newvia.SetParent(child);newvia.m_Uuid.Clone(p.KIID());newvia.SetPosition(p.VECTOR2I(10000000,4000000));newvia.SetNet(child.FindNet('SUPPLY'));child.Add(newvia)
    newzone=p.Cast_to_ZONE(zone.Duplicate(False));newzone.SetParent(child);newzone.m_Uuid.Clone(p.KIID());newzone.SetNet(child.FindNet('SUPPLY'));newzone.SetLayer(child.GetLayerID('In3.Cu'));newzone.SetZoneName('new-process-copy');child.Add(newzone)
    p.ZONE_FILLER(child).Fill(child.Zones());candidate=tmp_path/'candidate.kicad_pcb';_save(child,candidate)
    _,nodes=literal._nodes(candidate);key=str(newzone.m_Uuid.AsString());node=nodes[key]
    packet=dict(schema=1,source=authority.pin(source),candidate=authority.pin(candidate),donors=dict(original=authority.pin(donor)),
        profile=dict(kind='registered',property='CEC_FAB_PROFILE',value='jlcpcb_6l_pofv_signal'),
        new_zones=[dict(uuid=key,authority='original',template_uuid=str(zone.m_Uuid.AsString()),name='new-process-copy',net='SUPPLY',native_layer='In3.Cu',outline_nm=authority.outline_nm(node),net_role='supply',allowed_signal_layers=[],allow_native_refill=True)])
    return source,candidate,donor,packet


def test_default_still_refuses_missing_template_and_explicit_ancestry_passes(tmp_path):
    source,candidate,_,packet=fixture(tmp_path)
    old=bulk.receive(source,candidate);assert not old['ok'] and any('requires_source_process_template'in e for e in old['errors']),old
    result=bulk.receive(source,candidate,process_authority=packet)
    assert result['ok'],result
    assert len(result['process_authority']['actual_native_template_matches'])==2
    assert result['process_authority']['independent_native_fill_compiler']['algorithm']=='native-priority-settle-v1'
    assert result['process_authority']['raw_KiCad_full_batch_fixed_point_claimed'] is False
    assert not result['process_authority']['current_qualified'] and not result['release_authority']


@pytest.mark.parametrize('fault',[
    'source_hash','companion_hash','drill','annulus','span','treatment','zone_clearance',
    'intent_net','intent_layer','intent_outline','intent_name','signal_layer','net_role','fill_permission',
    'metadata','donor_profile','donor_stack','donor_companion','filled_cache'])
def test_process_controls_reject_actual_native_or_binding_tamper(tmp_path,fault):
    source,candidate,donor,packet=fixture(tmp_path);target=candidate
    if fault=='source_hash':packet['donors']['original']['sha256']='0'*64
    elif fault=='companion_hash':packet['donors']['original']['companions']['.kicad_pro']='0'*64
    elif fault.startswith('intent_'):
        row=packet['new_zones'][0]
        if fault=='intent_net':row['net']='RETURN'
        elif fault=='intent_layer':row['native_layer']='B.Cu'
        elif fault=='intent_name':row['name']='changed'
        else:row['outline_nm'][0][0][0]+=1
    elif fault=='signal_layer':
        root,nodes=literal._nodes(candidate);key=packet['new_zones'][0]['uuid'];authority._field(nodes[key],'layer')[0][1]='"B.Cu"'
        candidate.write_text(literal._render(root));packet['new_zones'][0]['native_layer']='B.Cu';packet['candidate']=authority.pin(candidate)
    elif fault=='net_role':packet['new_zones'][0]['net_role']='ground'
    elif fault=='fill_permission':packet['new_zones'][0]['allow_native_refill']=False
    else:
        if fault.startswith('donor_'):target=donor
        root,nodes=literal._nodes(target)
        if fault in ('drill','annulus','span','treatment'):
            via=next(n for n in nodes.values() if n[0]=='via')
            if fault=='drill':authority._field(via,'drill')[0][1]='0.401'
            elif fault=='annulus':authority._field(via,'size')[0][1]='0.799'
            elif fault=='span':authority._field(via,'layers')[0][2]='"In1.Cu"'
            else:via.append(['filling','no'])
        elif fault=='zone_clearance':
            zone=next(n for n in nodes.values() if n[0]=='zone');authority._field(authority._field(zone,'connect_pads')[0],'clearance')[0][1]='0.199'
        elif fault=='filled_cache':
            zone=next(n for n in nodes.values() if n[0]=='zone');pt=authority._field(authority._field(zone,'filled_polygon')[0],'pts')[0][1];pt[1]=str(float(pt[1])+.001)
        elif fault in ('metadata','donor_profile'):
            prop=next(n for n in root[1:] if isinstance(n,list) and len(n)==3 and n[:2]==['property','"CEC_FAB_PROFILE"']);prop[2]='"unknown-profile"'
        elif fault=='donor_stack':
            general=next(n for n in root[1:] if isinstance(n,list) and n[0]=='general');authority._field(general,'thickness')[0][1]='1.7'
        elif fault=='donor_companion':donor.with_suffix('.kicad_pro').write_text('{"altered":true}')
        target.write_text(literal._render(root));binding=authority.pin(target)
        if target==candidate:packet['candidate']=binding
        else:packet['donors']['original']=binding
    result=bulk.receive(source,candidate,process_authority=packet)
    assert not result['ok'],(fault,result)


def test_absent_or_unqualified_profile_refuses(tmp_path):
    source,candidate,_,packet=fixture(tmp_path);packet['profile']['value']='unqualified'
    result=bulk.receive(source,candidate,process_authority=packet)
    assert not result['ok'] and any('profile'in error for error in result['errors'])


@pytest.mark.parametrize('fault',['unknown_profile','missing_roles','wrong_copper','wrong_board_thickness'])
def test_even_matching_all_boards_cannot_qualify_invalid_source_profile(tmp_path,fault):
    source,candidate,donor,packet=fixture(tmp_path)
    for path in (source,candidate,donor):
        root,_=literal._nodes(path)
        if fault in ('unknown_profile','missing_roles'):
            key='CEC_FAB_PROFILE' if fault=='unknown_profile' else 'CEC_STACKUP_ROLES'
            prop=next(r for r in root[1:] if isinstance(r,list) and len(r)==3 and r[:2]==['property','"'+key+'"'])
            prop[2]='"unqualified"'
        elif fault=='wrong_board_thickness':
            general=next(r for r in root[1:] if isinstance(r,list) and r[0]=='general')
            authority._field(general,'thickness')[0][1]='1.7'
        else:
            setup=next(r for r in root[1:] if isinstance(r,list) and r[0]=='setup');stack=authority._field(setup,'stackup')[0]
            copper=next(r for r in stack[1:] if isinstance(r,list) and r[:2]==['layer','"F.Cu"'])
            authority._field(copper,'thickness')[0][1]='0.001'
        path.write_text(literal._render(root))
    packet['source']=authority.pin(source);packet['candidate']=authority.pin(candidate);packet['donors']['original']=authority.pin(donor)
    if fault=='unknown_profile':packet['profile']['value']='unqualified'
    result=bulk.receive(source,candidate,process_authority=packet)
    assert not result['ok'] and any('unqualified'in e for e in result['errors']),result


@pytest.mark.parametrize('target_name',['source','candidate','donor'])
@pytest.mark.parametrize('companion',[False,True])
def test_pins_revalidated_after_original_core_receiving(tmp_path,monkeypatch,target_name,companion):
    source,candidate,donor,packet=fixture(tmp_path)
    target={'source':source,'candidate':candidate,'donor':donor}[target_name]
    target=target.with_suffix('.kicad_pro') if companion else target
    original=bulk._saved_group_layout
    def mutate_after_verification(path):
        # Harmless native/project whitespace must still invalidate the exact
        # pinned family, even when the original checks accept its semantics.
        target.write_text(target.read_text()+'\n')
        return original(path)
    monkeypatch.setattr(bulk,'_saved_group_layout',mutate_after_verification)
    result=bulk.receive(source,candidate,process_authority=packet)
    expected='companion_pin_mismatch' if companion else 'source_hash_mismatch'
    assert not result['ok'] and any(expected in error for error in result['errors']),result
