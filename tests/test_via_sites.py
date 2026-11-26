"""Native, product-neutral via retargeting and branch-preservation checks."""
import time

import pcbnew as p
import pytest

from cec_native_items import create_empty_board
from cec_campaign import edit_ops
from cec_pipeline.via_sites import NativeSites, lattice_paths


def vec(point):
    return p.VECTOR2I(*(round(value * 1e6) for value in point))


def add_track(board, net, a, b, layer=p.F_Cu, width=200000):
    track=p.PCB_TRACK(board);track.SetNet(board.FindNet(net));track.SetLayer(layer)
    track.SetStart(vec(a));track.SetEnd(vec(b));track.SetWidth(width);board.Add(track)
    return track


@pytest.fixture
def native():
    board=create_empty_board();board.SetCopperLayerCount(2)
    board.Add(p.NETINFO_ITEM(board,'signal'));board.Add(p.NETINFO_ITEM(board,'foreign'))
    corners=((0,0),(20,0),(20,20),(0,20))
    for a,b in zip(corners,(*corners[1:],corners[0])):
        edge=p.PCB_SHAPE(board);edge.SetShape(p.SHAPE_T_SEGMENT);edge.SetLayer(p.Edge_Cuts)
        edge.SetStart(vec(a));edge.SetEnd(vec(b));edge.SetWidth(50000);board.Add(edge)
    via=p.PCB_VIA(board);via.SetPosition(vec((10,10)));via.SetWidth(600000);via.SetDrill(300000)
    via.SetLayerPair(p.F_Cu,p.B_Cu);via.SetViaType(p.VIATYPE_THROUGH)
    via.SetNet(board.FindNet('signal'));board.Add(via)
    tracks=[add_track(board,'signal',(5,10),(10,10)),
            add_track(board,'signal',(10,10),(15,10),width=300000),
            add_track(board,'signal',(10,15),(10,10),p.B_Cu)]
    return board,via,tracks


def planner(native):
    board,via,_=native
    return NativeSites(board,via.m_Uuid.AsString(),'move',0.15)


def test_retargets_every_branch_without_old_endpoint_stubs(native):
    board,via,tracks=native
    proposed=planner(native).site([11000000,11000000])
    assert 'blocked' not in proposed
    paths=[op for op in proposed['operations'] if op['kind']=='track_path']
    assert len(paths)==3
    assert {op['uuid'] for op in paths}=={track.m_Uuid.AsString() for track in tracks}
    assert all(op['points_nm'][-1]==[11000000,11000000] for op in paths)
    assert all([10000000,10000000] not in op['points_nm'] for op in paths)
    original={track.m_Uuid.AsString():(track.GetWidth(),track.GetLayer(),
        p.VECTOR2I(track.GetEnd() if track.GetStart()==vec((10,10)) else track.GetStart())) for track in tracks}
    edit_ops.apply(board,proposed['operations'],identity='generic-test',deadline=time.monotonic()+2)
    assert via.GetPosition()==vec((11,11))
    for track in tracks:
        width,layer,far=original[track.m_Uuid.AsString()]
        assert track.GetWidth()==width and track.GetLayer()==layer
        assert track.GetStart()==far
    # Every replacement leg retains native net/layer/width; all paths are octilinear.
    for op in paths:
        for a,b in zip(op['points_nm'],op['points_nm'][1:]):
            dx,dy=abs(a[0]-b[0]),abs(a[1]-b[1])
            assert dx==0 or dy==0 or dx==dy


@pytest.mark.parametrize('restriction',['locked','grouped'])
def test_refuses_incident_track_layout_restrictions(native,restriction):
    board,_,tracks=native
    if restriction=='locked':tracks[0].SetLocked(True)
    else:
        group=p.PCB_GROUP(board);group.SetName('private-group');board.Add(group);group.AddItem(tracks[0])
    with pytest.raises(ValueError,match='incident track must be unlocked and ungrouped'):
        planner(native)


def test_refuses_interior_branch_on_replaced_segment(native):
    board,_,_=native
    add_track(board,'signal',(7,10),(7,8))
    with pytest.raises(ValueError,match='interior or overlapping branch'):
        planner(native)


def test_refuses_collinear_overlapping_branch(native):
    board,_,_=native
    add_track(board,'signal',(10,10),(8,10))
    with pytest.raises(ValueError,match='collinear overlapping'):
        planner(native)


def test_preserves_remote_endpoint_tee(native):
    board,_,_=native
    branch=add_track(board,'signal',(5,10),(5,7))
    proposed=planner(native).site([11000000,11000000])
    assert 'blocked' not in proposed
    assert branch.m_Uuid.AsString() not in {op.get('uuid') for op in proposed['operations']}
    far=[op for op in proposed['operations'] if op['kind']=='track_path' and op['points_nm'][0]==[5000000,10000000]]
    assert len(far)==1


def test_refuses_via_on_track_interior(native):
    board,_,tracks=native
    board.Remove(tracks[0])
    add_track(board,'signal',(5,10),(15,10))
    with pytest.raises(ValueError,match='interior contact'):
        planner(native)


def test_full_replacement_path_screens_foreign_copper(native):
    board,_,_=native
    add_track(board,'foreign',(7,0.5),(7,19.5),p.F_Cu,width=500000)
    proposed=planner(native).site([11000000,11000000])
    assert 'blocked' in proposed


def test_rejects_board_edge(native):
    assert planner(native).site([100000,100000])['blocked']=='board edge'


def test_rejects_original_seat(native):
    assert planner(native).site([10000000,10000000])['blocked']=='original seat'


@pytest.mark.parametrize('point',[[True,1],[1.0,1],[2_000_000_001,1]])
def test_rejects_invalid_native_coordinates(native,point):
    with pytest.raises(ValueError):planner(native).site(point)


def test_lattice_paths_preserve_actual_endpoints():
    for path in lattice_paths([5,9],[17,13]):
        assert path[0]==[5,9] and path[-1]==[17,13]
        assert len(path)==3


@pytest.mark.parametrize('override_net',['foreign','signal'])
def test_authored_net_clearance_applies_to_via_and_broad_phase(native,override_net):
    board,via,_=native
    add_track(board,'foreign',(10.7,11.8),(11.3,11.8),p.F_Cu)
    assert 'blocked' not in planner(native).site([11000000,11000000])
    strict=NativeSites(board,via.m_Uuid.AsString(),'move',0.15,net_clearance_mm={override_net:0.6})
    assert strict.site([11000000,11000000])['blocked']=='routed copper: foreign'


@pytest.mark.parametrize('mapping',[[],{'':0.5},{'signal':True},{'signal':0},
    {'signal':float('nan')},{'signal':float('inf')},{'signal':5.1},{'signal':'0.5'}])
def test_invalid_authored_net_clearances_fail_closed(native,mapping):
    board,via,_=native
    with pytest.raises(ValueError):
        NativeSites(board,via.m_Uuid.AsString(),'move',0.15,net_clearance_mm=mapping)


@pytest.mark.parametrize('clearance',[True,None,'0.2',0,float('nan'),float('inf'),5.1])
def test_invalid_base_clearance_fails_closed(native,clearance):
    board,via,_=native
    with pytest.raises(ValueError):
        NativeSites(board,via.m_Uuid.AsString(),'move',clearance)
