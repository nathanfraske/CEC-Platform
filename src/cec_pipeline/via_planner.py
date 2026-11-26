"""Rank native via trials; never write a PCB or certify an electrical/thermal rating."""
from __future__ import annotations
import argparse
from collections import Counter
import json, math
from pathlib import Path
from .via_fields import Electrical, Thermal, bound, check, digest, packet, rank


def plan(path, *, sandbox=None):
    from .via_sites import NativeSites
    import pcbnew
    path=Path(path).resolve(strict=True);root=path.parent
    check(sandbox is None or path.is_relative_to(sandbox),'manifest outside workspace')
    check(path.stat().st_size<=1024**2,'manifest too large')
    manifest_pin=digest(path)
    req=json.loads(path.read_text());check(req['schema']=='cec.via_plan.v1','unknown schema')
    get=lambda s:bound(s,root,sandbox)
    bp=get(req['board']);sha=req['board']['sha256'];board=pcbnew.LoadBoard(str(bp))
    net=req['field_net'];mode=req['mode'];tpl=req['template_uuid']
    seats=NativeSites(board,tpl,mode,req['clearance_mm'],req.get('allow_local_windows',[]),req.get('net_clearance_mm',{}))
    check((seats.net==net if mode=='add' else seats.net!=net),'add on field net or relocate a foreign-net obstacle')
    lids=list(seats.layers)
    layers=[next((l for l in lids if board.GetLayerName(l)==s),None) for s in req['field_layers']]
    check(len(set(layers))==len(layers) and None not in layers and len(layers)>=(2 if mode=='add' else 1),'invalid field layers')
    cold,hot=req['ring_radii_mm'];check(all(math.isfinite(i) for i in (cold,hot)) and 0<=cold<hot<=10,'invalid sampling radii')
    cases=req['cases'];check(1<=len(cases)<=8 and len({c['id'] for c in cases})==len(cases),'ambiguous load cases')
    fields=[]
    for c in cases:
        meta=json.loads(get(c['receipt']).read_text())
        check(meta['board_sha256']==sha and {int(k):v for k,v in meta['layer_names'].items()}==
              {l:board.GetLayerName(l) for l in lids},'electrical source or layers mismatch')
        check(c['net']==net and meta.get('net')==net and meta.get('case_id')==c['id'] and
              meta.get('graph_sha256')==c['graph']['sha256'],'electrical case, net or graph identity mismatch')
        z=packet(get(c['graph']),('x','y','nodes','V','R','a','b','layer'))
        fields.append((c['id'],Electrical(z,meta,net,lids)))
    ts=req['thermal_reference'];meta=json.loads(get(ts['receipt']).read_text())
    check(meta['board_sha256']==sha and meta['field_sha256']==ts['field']['sha256'],'thermal board/field mismatch')
    check(meta.get('case_id')==ts['id'] and meta.get('copper_slices')==ts['copper_slices'],'thermal case or layer map mismatch')
    mapping={l:ts['copper_slices'][board.GetLayerName(l)] for l in lids}
    therm=Thermal(packet(get(ts['field']),('x','y','board_C')),mapping)
    grid=req['sites_nm'];check(isinstance(grid,list) and 0<len(grid)<=1024 and
        all(type(pt)==list and len(pt)==2 and all(type(i)==int and abs(i)<=2_000_000_000 for i in pt) for pt in grid)
        and len({tuple(pt) for pt in grid})==len(grid),'supply 1..1024 unique native points')
    budget=req.get('native_screen_limit',128);limit=req.get('limit',10)
    check(type(budget)==int and type(limit)==int and 1<=limit<=budget<=256,'invalid screening bounds')
    baseline=[f.sample(seats.start,layers,cold,hot) for _,f in fields] if mode=='move' else None
    old_t=therm.sample(seats.start,layers)[0] if mode=='move' else None
    rows=[];reject=Counter()
    for pt in grid:
        scores={}; peak,span=therm.sample(pt,layers)
        for idx,(case,f) in enumerate(fields):
            dv,pressure=f.sample(pt,layers,cold,hot)
            v=dv if mode=='add' else baseline[idx][1]-pressure
            if v is None:break
            scores[case]=v
        if len(scores)!=len(fields) or min(scores.values())<=0:
            reject['no positive electrical proxy in every requested case']+=1;continue
        rows.append(dict(at_nm=pt,case_electrical_proxies=scores,worst_electrical_proxy=min(scores.values()),
                         thermal_proxy_K=span if mode=='add' else old_t-peak,
                         reference_local_peak_C=peak,reference_through_stack_span_K=span))
    # Budget is explicit. A proposed route/temperature tradeoff should not be hidden simply
    # because the most favorable electrical seats cluster on top of a component.
    priority=sorted(rows,key=lambda r:(-r['worst_electrical_proxy'],r['at_nm']))
    thermal_priority=sorted(rows,key=lambda r:(-r['thermal_proxy_K'],-r['worst_electrical_proxy'],r['at_nm']))
    chosen={};accepted=[]
    for pair in zip(priority,thermal_priority):
        for row in pair:
            if len(chosen)<budget:chosen.setdefault(tuple(row['at_nm']),row)
    for row in chosen.values():
        route=seats.site(row['at_nm'])
        if 'blocked' in route:reject[route['blocked']]+=1;continue
        if mode=='add':
            touches=sorted(set(route['contact_layers'])&set(layers))
            scores={}
            for case,f in fields:
                dv,_=f.sample(row['at_nm'],touches,cold,hot)
                if dv is None or dv<=0:break
                scores[case]=dv
            if len(scores)!=len(fields):
                reject['fewer than two modeled same-net layer contacts']+=1;continue
            peak,span=therm.sample(row['at_nm'],touches)
            row.update(case_electrical_proxies=scores,worst_electrical_proxy=min(scores.values()),
                reference_local_peak_C=peak,reference_through_stack_span_K=span,thermal_proxy_K=span)
        accepted.append(dict(row,**route))
    ordered=rank(accepted)
    check(digest(bp)==sha and digest(path)==manifest_pin,'board or manifest changed during analysis')
    return dict(schema='cec.via_plan_result.v1',board_sha256=sha,manifest_sha256=manifest_pin,mode=mode,
        field_net=net,via_net=seats.net,template_uuid=tpl,original_nm=seats.start,
        thermal_reference=ts['id'],electrical_proxy=('cross_layer_mV' if mode=='add' else 'old_minus_new_ring_sheet_mW_per_mm2'),
        thermal_proxy=('local_cross_layer_K' if mode=='add' else 'old_minus_new_local_peak_K'),
        sampling={'requested':len(grid),'positive_proxy':len(rows),'native_screened':len(chosen),'eligible':len(accepted)},
        blocked=dict(sorted(reject.items())),trials=ordered[:limit],
        mandatory_checks=['refill and native DRC/opens','source-net, pierced-net and return IR/current across load cases',
            'barrel and neck current by physical cross-section','fresh changed-board temperature field','protected copper, Kelvin and mechanical checks'],
        model='Existing-field sensitivity only, not predicted improvement. Each trial is independent; never concatenate without replanning.',
        release_authority=False)


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('manifest',type=Path)
    p.add_argument('--output',type=Path,help='write new result; never overwrite');o=p.parse_args()
    try:
        result=json.dumps(plan(o.manifest),indent=2,allow_nan=False)
        if o.output:
            with o.output.open('x') as stream:stream.write(result+'\n')
        else:print(result)
    except (OSError,KeyError,ValueError,TypeError,StopIteration) as e:p.exit(2,'via planning refused: '+str(e)+'\n')

if __name__=='__main__':main()
