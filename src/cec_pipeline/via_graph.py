"""Collect one explicit native-net DC graph; never compute or claim temperature.

Run ``python -m cec_pipeline.via_graph BOARD CONFIG.json OUTPUT``. Config has
board_sha256, net, current_A, case_id, case, pitch_mm, plating_um,
resistivity_multiplier, stackup_oz (standard KiCad names), dielectric_mm
([{layers:[name,name],mm:number}]), source/sink ({pad_uuids:[],layers:[]}).
Graph V/R and accounting are at the solver's reference resistivity; the
explicit multiplier is applied by consumers, preserving graph-current identity.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import math
from pathlib import Path
import sys
import time
import numpy as np


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def require(ok, message):
    if not ok:
        raise ValueError(message)


def validate_spec(spec):
    """Pure validation, also usable without native KiCad bindings."""
    import re
    require(isinstance(spec, dict), 'config must be an object')
    require(re.fullmatch(r'[0-9a-f]{64}',spec.get('board_sha256','')) is not None,'explicit lowercase board SHA required')
    for key in ('net','case_id','case'):
        require(isinstance(spec.get(key),str) and bool(spec[key].strip()),f'explicit {key} required')
    for key in ('current_A','pitch_mm','plating_um','resistivity_multiplier'):
        v=spec.get(key)
        require(type(v) in (int,float) and math.isfinite(v) and v>0,f'positive finite {key} required')
    require(isinstance(spec.get('stackup_oz'),dict) and len(spec['stackup_oz'])>=2,'explicit stack required')
    stack=spec['stackup_oz']; order=['F.Cu','In1.Cu','In2.Cu','In3.Cu','In4.Cu','B.Cu']
    require(set(stack)<=set(order),'stack outside current solver supported layers')
    require(all(type(v) in (int,float) and math.isfinite(v) and v>0 for v in stack.values()),'invalid copper weight')
    active=[v for v in order if v in stack]
    rows=spec.get('dielectric_mm')
    require(isinstance(rows,list) and len(rows)==len(active)-1,'all adjacent dielectric interfaces required')
    pairs={}
    for row in rows:
        require(isinstance(row,dict) and isinstance(row.get('layers'),list) and len(row['layers'])==2,'invalid dielectric interface')
        pair=tuple(row['layers']);v=row.get('mm')
        require(pair not in pairs and type(v) in (int,float) and math.isfinite(v) and v>0,'invalid dielectric thickness')
        pairs[pair]=v
    require(set(pairs)==set(zip(active,active[1:])),'dielectric interfaces do not match explicit stack')
    for side in ('source','sink'):
        row=spec.get(side,{})
        for key in ('pad_uuids','layers'):
            values=row.get(key)
            require(isinstance(values,list) and len(values)>0 and all(isinstance(v,str) and v for v in values)
                    and len(values)==len(set(values)),f'explicit unique {side} {key} required')
        require(set(row['layers'])<=set(stack),f'{side} layer outside stack')
    require(not set(spec['source']['pad_uuids'])&set(spec['sink']['pad_uuids']),'source and sink overlap')
    return pairs


def capture_solution(sol, grid):
    nodes=np.asarray(sol['nodes'],dtype=np.int32)
    a,b,r,layer=zip(*sol['links'])
    z=dict(V=np.asarray(sol['V'],dtype=float),nodes=nodes,a=np.asarray(a,dtype=np.int32),
           b=np.asarray(b,dtype=np.int32),R=np.asarray(r,dtype=float),
           layer=np.asarray([-1 if v is None else v for v in layer],dtype=np.int16),
           x=np.asarray(grid.xc),y=np.asarray(grid.yc))
    require(nodes.shape==(len(z['V']),2) and np.isfinite(z['V']).all(),'invalid solved nodes')
    require(np.isfinite(z['R']).all() and (z['R']>0).all(),'invalid solved resistance')
    require(min(z['a'].min(),z['b'].min())>=0 and max(z['a'].max(),z['b'].max())<len(nodes),'invalid solved edges')
    account=dict(sol.get('accounting') or {})
    joule=float(np.sum((z['V'][z['a']]-z['V'][z['b']])**2/z['R']))
    work=account.get('terminal_work_W',math.nan);residual=abs(joule-work)
    require(math.isfinite(work) and residual<=max(1e-12,abs(work)*1e-6)
            and account.get('kirchhoff_relative_residual',math.inf)<=1e-6
            and account.get('omitted_terminal_nodes')==0,'unproved current/energy accounting')
    account.update(joule_W=joule,energy_residual_W=residual,energy_conserved=True)
    return z,account


def graph_receipt(spec, graph_sha256, layer_names, reference_resistivity, accounting, topology_receipt):
    """One shared publisher contract, including the planner's case identity."""
    return dict(schema=1,net=spec['net'],case_id=spec['case_id'],board_sha256=spec['board_sha256'],
                graph_sha256=graph_sha256,layer_names=layer_names,pitch_mm=spec['pitch_mm'],
                resistivity_multiplier=spec['resistivity_multiplier'],reference_resistivity_ohm_m=reference_resistivity,
                accounting=accounting,inputs=spec,topology_receipt=topology_receipt,
                temperature_computed=False,ampacity_claimed=False,qualification=False,
                resistance_convention='V, R and accounting at reference resistivity; multiply voltage/loss by resistivity_multiplier')


def collect(board_path, spec, output, *, budget_s=8.):
    dielectric=validate_spec(spec)
    require(math.isfinite(budget_s) and 0<budget_s<=30,'budget must be in (0,30] seconds')
    board_path=Path(board_path).resolve(strict=True);output=Path(output)
    require(digest(board_path)==spec['board_sha256'],'board SHA mismatch')
    if output.exists():raise FileExistsError(output)
    # Native modules remain lazy so specification/refusal tests need no KiCad.
    scripts=Path(__file__).resolve().parents[2]/'scripts'
    sys.path.insert(0,str(scripts))
    import cec_swig_guard
    import pcbnew as pcb
    import cec_thermal2d as th
    import cec_thermal_raster_topology as topology
    board=pcb.LoadBoard(str(board_path))
    enabled=th._enabled_std_layers(board,dict(th.STD_CU_LAYERS))
    require(set(enabled.values())==set(spec['stackup_oz']) and len(enabled)==len(board.GetEnabledLayers().CuStack()),'explicit stack must match all native enabled copper layers')
    layer_ids={name:lid for lid,name in enabled.items()}
    pads={p.m_Uuid.AsString():p for p in board.GetPads()}
    ov={}
    for side in ('source','sink'):
        row=spec[side];refs=[]
        for uid in row['pad_uuids']:
            require(uid in pads and pads[uid].GetNetname()==spec['net'],'terminal UUID absent or wrong net')
            pad=pads[uid]
            for name in row['layers']:
                lid=layer_ids[name]
                require(pad.IsOnLayer(lid) and pad.FlashLayer(lid),'terminal missing explicit copper face')
            refs.append(pad.GetParentFootprint().GetReference())
        ov[side+'_pad_uuids']=row['pad_uuids'];ov[side+'_layers']=row['layers']
        ov['refs_'+('src' if side=='source' else 'sink')]=sorted(set(refs))
    net=spec['net'];currents={net:spec['current_A']};overrides={net:ov}
    params=dict(currents=currents,overrides=overrides,stackup=spec['stackup_oz'],grid_mm=spec['pitch_mm'],
                include_traces=True,area_injection=True,ideal_pad_faces=False)
    started=time.monotonic()
    topo=topology.select_grid(board,th,**params,deadline=started+budget_s)
    require(topo.get('complete') is True and topo['selected_pitch_mm']==spec['pitch_mm'],'exact requested native topology incomplete')
    receipt=topology.make_receipt(board,topo,parameters=params)
    captured={}
    class ElectricalCaptured(Exception):pass
    def observe(sol,grid,*args,**kw):
        z,account=capture_solution(sol,grid);captured.update(graph=z,accounting=account)
        # Stop before any current-field/thermal processing. No fake thermal solve.
        raise ElectricalCaptured()
    original=th._joule_from_solution
    try:
        th._joule_from_solution=observe
        try:
            th.solve_board_thermal(str(board_path),stackup_oz=spec['stackup_oz'],net_currents=currents,
                grid_mm=spec['pitch_mm'],src_sink_override=overrides,t_plating_um=spec['plating_um'],
                dielectric_mm=dielectric,gnd_inner_layers=(),inner_3v3_layer=None,backend='cpu',rho_T=False,
                include_traces=True,area_injection=True,ideal_pad_faces=False,board_mask_enable=True,
                time_budget_s=max(.001,budget_s-(time.monotonic()-started)),raster_topology_receipt=receipt)
        except ElectricalCaptured:pass
    finally:
        th._joule_from_solution=original
    require(bool(captured),'no complete electrical graph captured')
    require(digest(board_path)==spec['board_sha256'],'board changed during capture')
    output.mkdir(parents=True,exist_ok=False)
    graph=output/'graph.npz'
    with graph.open('xb') as f:np.savez(f,**captured['graph'])
    report=graph_receipt(spec,digest(graph),
                {int(i):board.GetLayerName(int(i)) for i in board.GetEnabledLayers().CuStack()},
                th.RHO_CU,captured['accounting'],receipt)
    with (output/'receipt.json').open('x') as f:json.dump(report,f,indent=2,allow_nan=False)
    return report


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('board',type=Path);p.add_argument('config',type=Path);p.add_argument('output',type=Path)
    p.add_argument('--budget-s',type=float,default=8.)
    a=p.parse_args(argv)
    r=collect(a.board,json.loads(a.config.read_text()),a.output,budget_s=a.budget_s)
    print(json.dumps({k:r[k] for k in ('net','board_sha256','graph_sha256','temperature_computed')}))
    return 0

if __name__=='__main__':raise SystemExit(main())
