"""Real native polygon edits: private freedom, subtractive completed proof."""
import json
import subprocess
import time

import pcbnew
import pytest

import cec_field_coupling as field
from cec_native_items import create_empty_board
from cec_campaign import bulk_receiving, edit_ops, edits, protocol
from cec_campaign.identity import inspection, family
from test_bulk_edit_sessions import bare_workbench


def ring(x, y, width, height):
    return [[x,y],[x+width,y],[x+width,y+height],[x,y+height]]


def edges(parent, points, layer=pcbnew.Edge_Cuts):
    result=[]
    for a,b in zip(points,points[1:]+points[:1]):
        edge=pcbnew.PCB_SHAPE(parent);edge.SetShape(pcbnew.SHAPE_T_SEGMENT)
        edge.SetLayer(layer);edge.SetWidth(50000)
        edge.SetStart(pcbnew.VECTOR2I(*a));edge.SetEnd(pcbnew.VECTOR2I(*b))
        parent.Add(edge);result.append(edit_ops.uid(edge))
    return result


def save(board, path):
    field._save_field_snapshot(board,path)
    return path


def apply(board, ids, points):
    return edit_ops.apply(board,[dict(kind='board_outline',uuids=ids,polygon_nm=points)],
                          identity='arbitrary-outline',deadline=time.monotonic()+8.)


@pytest.mark.parametrize('x,y,width,height',[(0,0,23000000,31000000),
    (-17000000,33000000,43000000,19000000),(8000000,-12000000,11000000,17000000)])
def test_exact_one_mm_trim_arbitrary_rectangle_and_unrelated_geometry(tmp_path,x,y,width,height):
    board=create_empty_board();ids=edges(board,ring(x,y,width,height))
    marker=edges(board,ring(x+2000000,y+2000000,1000000,1000000),pcbnew.Dwgs_User)
    hole=edges(board,ring(x+3000000,y+3000000,1000000,1000000))
    source=save(board,tmp_path/'source.kicad_pcb')
    report=apply(board,ids,ring(x,y,width-1000000,height))
    candidate=save(board,tmp_path/'candidate.kicad_pcb')
    assert set(marker+hole)<=edit_ops.inventory(board).keys()
    received=bulk_receiving.receive(source,candidate)
    assert received['ok'],received
    assert received['substrate']['source_substrate_contains_candidate']
    assert received['substrate']['internal_cutouts_preserved']
    assert received['substrate']['material_removed']
    assert not received['substrate']['edge_clearance_and_assembly_qualified']
    assert report['operations'][0]['completed_substrate_subset_receiving_required']
    assert not report['drc_checked'] and not report['release_authority']


@pytest.mark.parametrize('fault,reason',[
    ('expansion','bulk_substrate_enlargement_refused'),
    ('hole','bulk_internal_substrate_cutouts_changed'),
    ('new_hole','bulk_internal_substrate_cutouts_changed'),
    ('disconnected','bulk_single_closed_connected_substrate_required'),
    ('stroke','bulk_outline_requires_source_edge_process'),
    ('invalid','bulk_single_closed_connected_substrate_required')])
def test_private_outline_can_be_written_but_completed_receiver_refuses(tmp_path,fault,reason):
    board=create_empty_board();outer=edges(board,ring(0,0,20000000,20000000))
    hole=edges(board,ring(3000000,3000000,2000000,2000000))
    source=save(board,tmp_path/'source.kicad_pcb')
    if fault=='hole': apply(board,hole,ring(4000000,3000000,2000000,2000000))
    elif fault=='new_hole':edges(board,ring(7000000,7000000,2000000,2000000))
    elif fault=='disconnected':edges(board,ring(30000000,0,2000000,2000000))
    else:
        apply(board,outer,ring(0,0,21000000 if fault=='expansion' else 19000000,20000000))
        if fault=='stroke':
            for item in board.GetDrawings():item.SetWidth(60000)
        if fault=='invalid':
            edge=next(e for e in board.GetDrawings()if edit_ops.uid(e)not in hole)
            edge.SetEnd(pcbnew.VECTOR2I(12300000,4560000))
    received=bulk_receiving.receive(source,save(board,tmp_path/'candidate.kicad_pcb'))
    assert not received['ok'] and reason in received['errors'],received


@pytest.mark.parametrize('point',[[False,0],[1.0,0],[2000000001,0]])
def test_outline_exact_nm_units_before_mutation(tmp_path,point):
    board=create_empty_board();ids=edges(board,ring(0,0,20000000,20000000))
    before=set(edit_ops.inventory(board))
    with pytest.raises(ValueError,match='exact_bounded_integer_nanometre_point_required'):
        apply(board,ids,[point,[19000000,0],[19000000,20000000],[0,20000000]])
    assert set(edit_ops.inventory(board))==before


def test_outline_rejects_crossing_ring_and_non_edge_uuid():
    board=create_empty_board();ids=edges(board,ring(0,0,20000000,20000000))
    with pytest.raises(ValueError,match='simple_nonzero_native_zone_outline_required'):
        apply(board,ids,[[0,0],[10000000,10000000],[10000000,0],[0,10000000]])
    other=edges(board,ring(0,0,1000000,1000000),pcbnew.Dwgs_User)
    with pytest.raises(ValueError,match='explicit_board_owned_line_or_arc_edges_required'):
        apply(board,other,ring(0,0,19000000,20000000))


def test_changed_outline_rechecks_stationary_body_against_actual_source_edge(tmp_path):
    board=create_empty_board();ids=edges(board,ring(0,0,20000000,20000000))
    owner=pcbnew.FOOTPRINT(board);owner.SetReference('J_ARBITRARY');board.Add(owner)
    owner.SetPosition(pcbnew.VECTOR2I(19000000,10000000))
    edges(owner,ring(18500000,9000000,1000000,2000000),pcbnew.F_CrtYd)
    source=save(board,tmp_path/'source.kicad_pcb')
    apply(board,ids,ring(0,0,19000000,20000000))
    candidate=save(board,tmp_path/'candidate.kicad_pcb')
    assert bulk_receiving.receive(source,candidate)['ok']
    received=bulk_receiving.bulk_mechanical(source,candidate,board_hint='synthetic')
    assert not received['ok'] and received['new_board_overhang_refs']==['J_ARBITRARY'],received
    assert received['moved_references']==[]
    assert received['edge_checked_references']==['J_ARBITRARY']


def test_outline_edit_persists_reopens_and_is_inspectable(tmp_path):
    wb,source,ids=bare_workbench(tmp_path)
    board=pcbnew.LoadBoard(str(source));edges(board,ring(0,0,50000000,50000000));save(board,source)
    original=wb._make_job
    def bind(name,request):
        key=original(name,request);path=wb.workspace/key/'job.json'
        binding=json.loads(path.read_text())
        binding.update(source_sha256=inspection.sha(source),source_family=family(source))
        path.write_text(json.dumps(binding));return key
    wb._make_job=bind
    initial=edits.begin(wb,'synthetic',inspection.sha(source),'Compact private substrate without expansion')
    rows=edits.inspect(wb,initial['session'])['items']
    edge_ids=[row['uuid']for row in rows if row.get('layer')=='Edge.Cuts']
    assert len(edge_ids)==4
    changed=edits.apply(wb,initial['session'],initial['revision'],[
        dict(kind='board_outline',uuids=edge_ids,polygon_nm=ring(0,0,49000000,50000000))])
    rows=edits.inspect(wb,initial['session'])['items']
    assert len([row for row in rows if row.get('layer')=='Edge.Cuts'])==4
    assert changed['revision']!=initial['revision']
    edits.checkout(wb,initial['session'],changed['revision'],initial['revision'])
    assert edits.inspect(wb,initial['session'])['revision']==initial['revision']


def test_protocol_publishes_literal_outline_operation():
    operation=next(row for row in protocol._EDIT_OPS
                   if row['properties']['kind']['const']=='board_outline')
    assert operation['required']==['kind','uuids','polygon_nm']
    assert operation['additionalProperties']is False


def test_retained_literal_positive_copper_beyond_compacted_edge_fails_native_drc(tmp_path):
    board=create_empty_board();ids=edges(board,ring(0,0,20000000,20000000))
    board.Add(pcbnew.NETINFO_ITEM(board,'ARBITRARY_POWER'))
    zone=pcbnew.ZONE(board);zone.SetNet(board.FindNet('ARBITRARY_POWER'));zone.SetLayer(pcbnew.F_Cu)
    zone.SetLocalClearance(200000);zone.SetMinThickness(100000)
    shape=pcbnew.SHAPE_POLY_SET();shape.NewOutline()
    for x,y in ring(1000000,1000000,18500000,18000000):shape.Append(x,y)
    zone.Outline().Append(shape);zone.SetFilledPolysList(pcbnew.F_Cu,shape);zone.SetIsFilled(True)
    board.Add(zone)
    source=save(board,tmp_path/'source.kicad_pcb')
    apply(board,ids,ring(0,0,19000000,20000000))
    candidate=save(board,tmp_path/'candidate.kicad_pcb')
    assert bulk_receiving.receive(source,candidate)['ok']
    report=tmp_path/'native-drc.json'
    process=subprocess.run(['kicad-cli','pcb','drc','--format','json','--output',str(report),
                            str(candidate)],capture_output=True,text=True,timeout=8.)
    assert process.returncode==0,process.stderr
    violations=json.loads(report.read_text())['violations']
    assert any(row['type']=='copper_edge_clearance'for row in violations),violations


def test_one_nm_expansion_is_not_a_geometric_tolerance(tmp_path):
    board=create_empty_board();ids=edges(board,ring(0,0,20000000,20000000))
    source=save(board,tmp_path/'source.kicad_pcb')
    apply(board,ids,ring(0,0,20000001,20000000))
    received=bulk_receiving.receive(source,save(board,tmp_path/'candidate.kicad_pcb'))
    assert not received['ok'] and 'bulk_substrate_enlargement_refused'in received['errors'],received


def test_curved_source_refuses_instead_of_receiving_tessellated_approximation(tmp_path):
    board=create_empty_board()
    points=[[0,0],[18000000,0],[20000000,2000000],[20000000,20000000],[0,20000000]]
    ids=edges(board,points)
    diagonal=edit_ops.inventory(board)[ids[1]]
    diagonal.SetShape(pcbnew.SHAPE_T_ARC)
    diagonal.SetArcGeometry(pcbnew.VECTOR2I(18000000,0),pcbnew.VECTOR2I(19414214,585786),
                            pcbnew.VECTOR2I(20000000,2000000))
    source=save(board,tmp_path/'source.kicad_pcb')
    apply(board,ids,ring(0,0,18000000,20000000))
    received=bulk_receiving.receive(source,save(board,tmp_path/'candidate.kicad_pcb'))
    assert not received['ok'] and received['errors']==['bulk_supported_exact_curved_boundary_required'],received


def test_moving_footprint_owned_cutout_cannot_hide_behind_pose_normalization(tmp_path):
    board=create_empty_board();edges(board,ring(0,0,20000000,20000000))
    owner=pcbnew.FOOTPRINT(board);owner.SetReference('H_ARBITRARY');board.Add(owner)
    owner.SetPosition(pcbnew.VECTOR2I(5000000,5000000))
    edges(owner,ring(4000000,4000000,2000000,2000000))
    source=save(board,tmp_path/'source.kicad_pcb')
    owner.Move(pcbnew.VECTOR2I(1000000,0))
    received=bulk_receiving.receive(source,save(board,tmp_path/'candidate.kicad_pcb'))
    assert not received['ok'] and 'bulk_internal_substrate_cutouts_changed'in received['errors'],received


def test_nonrectangular_concave_outline_trim_is_generic(tmp_path):
    board=create_empty_board()
    source_points=[[0,0],[30000000,0],[30000000,10000000],[20000000,10000000],
                   [20000000,30000000],[0,30000000]]
    ids=edges(board,source_points);source=save(board,tmp_path/'source.kicad_pcb')
    target=[[0,0],[29000000,0],[29000000,9000000],[19000000,9000000],
            [19000000,29000000],[0,29000000]]
    apply(board,ids,target)
    received=bulk_receiving.receive(source,save(board,tmp_path/'candidate.kicad_pcb'))
    assert received['ok'] and received['substrate']['material_removed'],received


def test_grouped_locked_outline_retains_process_and_unrelated_group_member(tmp_path):
    board=create_empty_board();ids=edges(board,ring(0,0,20000000,20000000))
    marker=edges(board,ring(2000000,2000000,1000000,1000000),pcbnew.Dwgs_User)
    for key in ids:edit_ops.inventory(board)[key].SetLocked(True)
    created=edit_ops.apply(board,[dict(kind='group_create',name='ordinary outline group',members=ids+marker)],
                           identity='outline-group',deadline=time.monotonic()+8.)
    group_id=created['operations'][0]['group_uuid'];source=save(board,tmp_path/'source.kicad_pcb')
    report=apply(board,ids,ring(0,0,19000000,20000000))
    candidate=save(board,tmp_path/'candidate.kicad_pcb')
    received=bulk_receiving.receive(source,candidate)
    assert received['ok'],received
    assert report['changed_locked_layout_uuids']==sorted(ids)
    rows=edit_ops.inventory(board);members={edit_ops.uid(row)for row in rows[group_id].GetItems()}
    assert set(marker)<=members and len(members)==8
    assert all(rows[key].IsLocked()for key in members-set(marker))


def rounded_edges(board,x,y,width,height,*,r=2000000,mid_offsets=None):
    m=585787
    sides=[([x+r,y],[x+width-r,y]),([x+width,y+r],[x+width,y+height-r]),
           ([x+width-r,y+height],[x+r,y+height]),([x,y+height-r],[x,y+r])]
    curves=[([x+width-r,y],[x+width-m,y+m],[x+width,y+r]),
            ([x+width,y+height-r],[x+width-m,y+height-m],[x+width-r,y+height]),
            ([x+r,y+height],[x+m,y+height-m],[x,y+height-r]),
            ([x,y+r],[x+m,y+m],[x+r,y])]
    if mid_offsets is not None:
        corners=[(x+width,y),(x+width,y+height),(x,y+height),(x,y)]
        curves=[(a,[corner[0]+offset[0],corner[1]+offset[1]],b)
                for (a,_m,b),corner,offset in zip(curves,corners,mid_offsets)]
    for a,b in sides:
        edge=pcbnew.PCB_SHAPE(board);edge.SetShape(pcbnew.SHAPE_T_SEGMENT)
        edge.SetLayer(pcbnew.Edge_Cuts);edge.SetWidth(50000)
        edge.SetStart(pcbnew.VECTOR2I(*a));edge.SetEnd(pcbnew.VECTOR2I(*b));board.Add(edge)
    for a,m,b in curves:
        edge=pcbnew.PCB_SHAPE(board);edge.SetShape(pcbnew.SHAPE_T_ARC)
        edge.SetLayer(pcbnew.Edge_Cuts);edge.SetWidth(50000)
        edge.SetArcGeometry(pcbnew.VECTOR2I(*a),pcbnew.VECTOR2I(*m),pcbnew.VECTOR2I(*b));board.Add(edge)


def compaction_edge_rows(board,dx,dy):
    """Test-only explicit geometry author, not production search/authority."""
    drawings=[e for e in board.GetDrawings()if e.GetLayer()==pcbnew.Edge_Cuts
              and e.GetShape()in(pcbnew.SHAPE_T_SEGMENT,pcbnew.SHAPE_T_ARC)]
    right=max(e.GetStart().x for e in drawings);bottom=max(e.GetStart().y for e in drawings)
    shifts={};arc_shifts={}
    for obj in drawings:
        if obj.GetShape()!=pcbnew.SHAPE_T_ARC:continue
        ends=[tuple(obj.GetStart()),tuple(obj.GetEnd())]
        shift=[dx if any(x==right for x,y in ends)else 0,
               dy if any(y==bottom for x,y in ends)else 0]
        arc_shifts[edit_ops.uid(obj)]=shift
        for point in ends:shifts[point]=shift
    rows=[]
    for obj in drawings:
        key=edit_ops.uid(obj);a=tuple(obj.GetStart());b=tuple(obj.GetEnd())
        shift=lambda point,delta:[v+d for v,d in zip(point,delta)]
        row=dict(uuid=key,start_nm=shift(a,shifts.get(a,[0,0])),end_nm=shift(b,shifts.get(b,[0,0])))
        if obj.GetShape()==pcbnew.SHAPE_T_ARC:
            row['mid_nm']=shift(tuple(obj.GetArcMid()),arc_shifts[key])
        rows.append(row)
    return rows


@pytest.mark.parametrize('x,y,dx,dy',[(0,0,0,-2000000),(-17000000,33000000,-1000000,-2000000),
                                    (8000000,-12000000,-2000000,0)])
def test_literal_rounded_corner_translation_proves_arbitrary_inward_compaction(tmp_path,x,y,dx,dy):
    board=create_empty_board();rounded_edges(board,x,y,30000000,40000000)
    source=save(board,tmp_path/'source.kicad_pcb')
    edit_ops.apply(board,[dict(kind='board_edges',edges=compaction_edge_rows(board,dx,dy))],
                   identity='rounded-arbitrary',deadline=time.monotonic()+8.)
    candidate=save(board,tmp_path/'candidate.kicad_pcb')
    received=bulk_receiving.receive(source,candidate)
    assert received['ok'],received
    assert received['substrate']['subset_proof']=='exact_literal_monotone_rounded_boundary'
    assert received['substrate']['material_removed']


@pytest.mark.parametrize('fault',['one_nm_expansion','one_nm_corner_change','radius_change'])
def test_rounded_subset_never_uses_a_coordinate_or_curve_tolerance(tmp_path,fault):
    board=create_empty_board();rounded_edges(board,0,0,30000000,40000000)
    source=save(board,tmp_path/'source.kicad_pcb')
    rows=compaction_edge_rows(board,1 if fault=='one_nm_expansion'else 0,0)
    if fault!='one_nm_expansion':
        row=next(row for row in rows if 'mid_nm'in row)
        row['mid_nm'][0]+=1 if fault=='one_nm_corner_change'else 100000
    edit_ops.apply(board,[dict(kind='board_edges',edges=rows)],
                   identity='rounded-refusal',deadline=time.monotonic()+8.)
    received=bulk_receiving.receive(source,save(board,tmp_path/'candidate.kicad_pcb'))
    assert not received['ok'],received


@pytest.mark.parametrize('rounded',[False,True])
@pytest.mark.parametrize('change_hole',[False,True])
def test_curved_internal_cutout_retains_exact_native_identity(tmp_path,rounded,change_hole):
    board=create_empty_board()
    if rounded:rounded_edges(board,0,0,30000000,40000000)
    else:outer=edges(board,ring(0,0,30000000,40000000))
    circle=pcbnew.PCB_SHAPE(board);circle.SetShape(pcbnew.SHAPE_T_CIRCLE)
    circle.SetLayer(pcbnew.Edge_Cuts);circle.SetWidth(50000)
    circle.SetStart(pcbnew.VECTOR2I(10000000,10000000));circle.SetEnd(pcbnew.VECTOR2I(11000000,10000000))
    board.Add(circle);source=save(board,tmp_path/'source.kicad_pcb')
    if rounded:
        edit_ops.apply(board,[dict(kind='board_edges',edges=compaction_edge_rows(board,0,-2000000))],
                       identity='curved-cutout',deadline=time.monotonic()+8.)
    else:apply(board,outer,ring(0,0,30000000,38000000))
    if change_hole:circle.SetEnd(pcbnew.VECTOR2I(11000001,10000000))
    received=bulk_receiving.receive(source,save(board,tmp_path/'candidate.kicad_pcb'))
    assert received['ok']is not change_hole,received


@pytest.mark.parametrize('fault',[None,'one_nm_curve','one_nm_expansion'])
def test_unequal_native_corners_with_off_circle_rounded_midpoints(tmp_path,fault):
    # Source-derived literal corner offsets exercise real native center
    # quantization; use another board size, without a board/ref identity gate.
    board=create_empty_board()
    rounded_edges(board,0,0,37000000,43000000,r=2499884,
                  mid_offsets=[[-732200,732199],[-732200,-732200],
                               [732199,-732200],[732199,732199]])
    source=save(board,tmp_path/'source.kicad_pcb')
    rows=compaction_edge_rows(board,0,1 if fault=='one_nm_expansion'else -2000000)
    if fault=='one_nm_curve':
        row=next(row for row in rows if 'mid_nm'in row and row['mid_nm'][1]>30000000)
        row['mid_nm'][0]+=1
    edit_ops.apply(board,[dict(kind='board_edges',edges=rows)],
                   identity='native-unequal-corners',deadline=time.monotonic()+8.)
    received=bulk_receiving.receive(source,save(board,tmp_path/'candidate.kicad_pcb'))
    assert received['ok']is (fault is None),received
