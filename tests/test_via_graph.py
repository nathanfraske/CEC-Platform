import copy
from types import SimpleNamespace
import numpy as np
import pytest
from cec_pipeline.via_graph import validate_spec,capture_solution,collect,graph_receipt


def spec():
    return dict(board_sha256='a'*64,net='CUSTOM',current_A=1.,case_id='normalized-transfer',case='normalized transfer probe; not a load',
                pitch_mm=.2,plating_um=18.,resistivity_multiplier=1.2,
                stackup_oz={'F.Cu':1.,'B.Cu':1.},dielectric_mm=[dict(layers=['F.Cu','B.Cu'],mm=1.5)],
                source=dict(pad_uuids=['source'],layers=['F.Cu']),sink=dict(pad_uuids=['sink'],layers=['B.Cu']))


def test_explicit_arbitrary_net():
    assert validate_spec(spec())=={('F.Cu','B.Cu'):1.5}


@pytest.mark.parametrize('key,value',[('board_sha256','wrong'),('current_A',0),('plating_um',float('nan')),
                                    ('resistivity_multiplier',-1),('case',''),('case_id',''),('stackup_oz',{'F.Cu':1.})])
def test_invalid_spec(key,value):
    s=spec();s[key]=value
    with pytest.raises(ValueError):validate_spec(s)


def test_duplicate_overlapping_and_missing_faces():
    for change in ('duplicate','overlap','missing'):
        s=spec()
        if change=='duplicate':s['source']['pad_uuids']=['source','source']
        if change=='overlap':s['sink']['pad_uuids']=['source']
        if change=='missing':s['source']['layers']=[]
        with pytest.raises(ValueError):validate_spec(s)


def test_missing_dielectric_and_unknown_stack():
    s=spec();s['dielectric_mm']=[]
    with pytest.raises(ValueError):validate_spec(s)
    s=spec();s['stackup_oz']['In9.Cu']=1.
    with pytest.raises(ValueError):validate_spec(s)


def solution():
    return dict(nodes=[(0,0),(0,1)],V=np.array([2.,0.]),links=[(0,1,2.,0)],
                accounting=dict(terminal_work_W=2.,kirchhoff_relative_residual=0.,omitted_terminal_nodes=0))


def test_synthetic_capture_conservation_reference_resistivity():
    z,a=capture_solution(solution(),SimpleNamespace(xc=[0.,1.],yc=[0.,1.]))
    assert set(z)=={'V','a','b','R','layer','nodes','x','y'}
    assert a['energy_conserved'] and a['joule_W']==2.
    assert ((z['V'][z['a']]-z['V'][z['b']])/z['R']).tolist()==[1.]


@pytest.mark.parametrize('change',['energy','omitted','negativeR','kirchhoff'])
def test_capture_refuses_unproved_graph(change):
    s=solution()
    if change=='energy':s['accounting']['terminal_work_W']=3.
    if change=='omitted':s['accounting']['omitted_terminal_nodes']=1
    if change=='negativeR':s['links']=[(0,1,-2.,0)]
    if change=='kirchhoff':s['accounting']['kirchhoff_relative_residual']=.1
    with pytest.raises(ValueError):capture_solution(s,SimpleNamespace(xc=[0.,1.],yc=[0.,1.]))


def test_board_sha_refusal_before_native_import(tmp_path):
    board=tmp_path/'board';board.write_text('not a board')
    with pytest.raises(ValueError,match='SHA'):collect(board,spec(),tmp_path/'out')
    assert not (tmp_path/'out').exists()


def test_output_no_overwrite_before_native_import(tmp_path):
    import hashlib
    board=tmp_path/'board';board.write_text('not a board');s=spec();s['board_sha256']=hashlib.sha256(board.read_bytes()).hexdigest()
    out=tmp_path/'out';out.mkdir();(out/'receipt.json').write_text('retained')
    with pytest.raises(FileExistsError):collect(board,s,out)
    assert (out/'receipt.json').read_text()=='retained'


def test_published_receipt_loads_actual_planner_until_missing_thermal(tmp_path,monkeypatch):
    """Case metadata must pass real planner loader, not just Electrical alone."""
    import json
    import pcbnew
    from cec_pipeline import via_planner,via_sites
    from cec_pipeline.via_graph import digest
    s=spec();s['pitch_mm']=1.
    board=tmp_path/'board.kicad_pcb';board.write_text('synthetic board binding');s['board_sha256']=digest(board)
    z,account=capture_solution(solution(),SimpleNamespace(xc=[0.,1.],yc=[0.,1.]))
    np.savez(tmp_path/'graph.npz',**z)
    meta=graph_receipt(s,digest(tmp_path/'graph.npz'),{0:'F.Cu',2:'B.Cu'},1.72e-8,account,{})
    (tmp_path/'receipt.json').write_text(json.dumps(meta))
    fakeboard=SimpleNamespace(GetLayerName=lambda lid:{0:'F.Cu',2:'B.Cu'}[lid])
    monkeypatch.setattr(pcbnew,'LoadBoard',lambda _:fakeboard)
    monkeypatch.setattr(via_sites,'NativeSites',lambda *a,**kw:SimpleNamespace(net='CUSTOM',layers=[0,2]))
    binding=lambda name:dict(path=name,sha256=digest(tmp_path/name))
    manifest=dict(schema='cec.via_plan.v1',board=binding('board.kicad_pcb'),field_net='CUSTOM',mode='add',
                  template_uuid='synthetic-only',clearance_mm=.2,field_layers=['F.Cu','B.Cu'],ring_radii_mm=[.2,.8],
                  cases=[dict(id=s['case_id'],net=s['net'],receipt=binding('receipt.json'),graph=binding('graph.npz'))],
                  thermal_reference=dict(receipt=dict(path='NO_THERMAL.json',sha256='0'*64)))
    path=tmp_path/'manifest.json';path.write_text(json.dumps(manifest))
    with pytest.raises(FileNotFoundError,match='NO_THERMAL'):via_planner.plan(path)
    # The earlier producer bug (only a prose case field) must fail before thermal.
    del meta['case_id'];(tmp_path/'receipt.json').write_text(json.dumps(meta))
    manifest['cases'][0]['receipt']=binding('receipt.json');path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError,match='case, net or graph identity'):via_planner.plan(path)
