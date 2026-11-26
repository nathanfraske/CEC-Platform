"""Real native polygon regression; no raster/area-only equivalence shortcut."""
import pcbnew as p
import pytest

from cec_native_items import create_empty_board
from cec_pipeline.via_fill_guard import receive
from cec_pipeline.via_fields import digest


def rect(x0,y0,x1,y1):
    poly=p.SHAPE_POLY_SET();poly.NewOutline()
    for x,y in ((x0,y0),(x1,y0),(x1,y1),(x0,y1)):poly.Append(round(x*1e6),round(y*1e6))
    return poly


def save(path,shapes):
    board=create_empty_board();board.SetCopperLayerCount(2)
    board.Add(p.NETINFO_ITEM(board,'target'));board.Add(p.NETINFO_ITEM(board,'protected'))
    for net,layer,poly in shapes:
        zone=p.ZONE(board);zone.SetNet(board.FindNet(net));zone.SetLayer(layer)
        zone.Outline().Append(poly);filled=poly.CloneDropTriangulation();filled.Fracture(False)
        zone.SetFilledPolysList(layer,filled);zone.SetIsFilled(True);board.Add(zone)
    p.SaveBoard(str(path),board)


def run(tmp_path,before,after,windows=None):
    a,b=tmp_path/'before.kicad_pcb',tmp_path/'after.kicad_pcb'
    save(a,before);save(b,after)
    policy=dict(schema='cec.via_fill_policy.v1',before_sha256=digest(a),after_sha256=digest(b),
                windows=[] if windows is None else windows)
    return receive(a,b,policy)


def window(net='target',layers=None,at=None,radius=1):
    return dict(net=net,layers=['F.Cu'] if layers is None else layers,
                at_nm=[5000000,5000000] if at is None else at,radius_mm=radius)


def test_overlapping_zones_are_union_not_summed_area(tmp_path):
    result=run(tmp_path,[('target',p.F_Cu,rect(1,1,6,6)),('target',p.F_Cu,rect(4,1,9,6))],
               [('target',p.F_Cu,rect(1,1,9,6))])
    assert result['ok'] and result['changes']==[]


def test_equal_area_displacement_is_not_equivalence(tmp_path):
    result=run(tmp_path,[('target',p.F_Cu,rect(1,1,6,6))],[('target',p.F_Cu,rect(2,1,7,6))])
    assert not result['ok']
    assert result['changes'][0]['lost_mm2']==5
    assert result['changes'][0]['gained_mm2']==5


def test_only_scoped_net_layer_and_disk_can_change(tmp_path):
    old=rect(1,1,9,9);new=old.CloneDropTriangulation();new.BooleanSubtract(rect(4.9,4.9,5.1,5.1))
    result=run(tmp_path,[('target',p.F_Cu,old)],[('target',p.F_Cu,new)],[window()])
    assert result['ok'] and result['changes'][0]['lost_mm2']>0
    assert result['changes'][0]['outside_lost_mm2']==0


@pytest.mark.parametrize('net,layer',[('protected',p.F_Cu),('target',p.B_Cu)])
def test_window_does_not_exempt_another_net_or_layer(tmp_path,net,layer):
    old=rect(1,1,9,9);new=old.CloneDropTriangulation();new.BooleanSubtract(rect(4.9,4.9,5.1,5.1))
    result=run(tmp_path,[(net,layer,old)],[(net,layer,new)],[window()])
    assert not result['ok']


def test_local_window_does_not_hide_remote_change_same_net(tmp_path):
    old=rect(1,1,9,9);new=old.CloneDropTriangulation()
    new.BooleanSubtract(rect(4.9,4.9,5.1,5.1));new.BooleanSubtract(rect(8,8,8.1,8.1))
    result=run(tmp_path,[('target',p.F_Cu,old)],[('target',p.F_Cu,new)],[window()])
    assert not result['ok'] and result['changes'][0]['outside_lost_mm2']>0


def test_subgrid_one_nm_strip_is_not_rounded_to_pass(tmp_path):
    result=run(tmp_path,[('target',p.F_Cu,rect(1,1,9,9))],
               [('target',p.F_Cu,rect(1,1,8.999999,9))])
    assert not result['ok']
    assert result['changes'][0]['outside_lost_mm2']>0


def test_removed_net_and_added_net_are_both_observed(tmp_path):
    result=run(tmp_path,[('target',p.F_Cu,rect(1,1,2,2))],
               [('protected',p.F_Cu,rect(1,1,2,2))])
    assert not result['ok'] and len(result['changes'])==2


@pytest.mark.parametrize('change',[{'radius_mm':True},{'radius_mm':float('nan')},
    {'radius_mm':0},{'at_nm':[True,0]},{'at_nm':[2_000_000_001,0]},
    {'layers':['F.Cu','F.Cu']},{'layers':['unknown']},{'net':''}])
def test_invalid_local_policy_refused(tmp_path,change):
    w=window();w.update(change)
    with pytest.raises(ValueError):run(tmp_path,[],[],[w])


def test_stale_board_pin_refused(tmp_path):
    a,b=tmp_path/'before.kicad_pcb',tmp_path/'after.kicad_pcb';save(a,[]);save(b,[])
    with pytest.raises(ValueError,match='identities'):
        receive(a,b,dict(schema='cec.via_fill_policy.v1',before_sha256='0'*64,
                         after_sha256=digest(b),windows=[]))


def test_unfilled_zone_is_not_evidence(tmp_path):
    a,b=tmp_path/'before.kicad_pcb',tmp_path/'after.kicad_pcb';save(a,[])
    board=create_empty_board();board.SetCopperLayerCount(2);board.Add(p.NETINFO_ITEM(board,'target'))
    zone=p.ZONE(board);zone.SetNet(board.FindNet('target'));zone.SetLayer(p.F_Cu)
    zone.Outline().Append(rect(1,1,9,9));zone.SetIsFilled(False);board.Add(zone);p.SaveBoard(str(b),board)
    with pytest.raises(ValueError,match='unfilled'):
        receive(a,b,dict(schema='cec.via_fill_policy.v1',before_sha256=digest(a),after_sha256=digest(b),windows=[]))


def test_changed_layer_stack_refused(tmp_path):
    a,b=tmp_path/'before.kicad_pcb',tmp_path/'after.kicad_pcb';save(a,[])
    board=create_empty_board();board.SetCopperLayerCount(4);p.SaveBoard(str(b),board)
    with pytest.raises(ValueError,match='stack'):
        receive(a,b,dict(schema='cec.via_fill_policy.v1',before_sha256=digest(a),after_sha256=digest(b),windows=[]))
