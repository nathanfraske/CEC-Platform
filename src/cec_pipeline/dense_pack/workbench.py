"""Direct, JSON-in/out overseer controls. A probe never edits a board.

Sensitivity belongs to an individual source/sink branch, not a voltage, clock
frequency, or inferred net-name prefix. No defaults for acceptable current,
rise-time, return plane, geometry or voltage drop are silently invented.
"""
from __future__ import annotations
import argparse, hashlib, json, math, sys
from pathlib import Path
from .channels import read_native, corridor, file_sha

CLASSES={'clock','crystal','kelvin','differential','memory','bypass','dc_distribution','control'}
CRITICAL={'clock','crystal','kelvin','differential','memory','bypass'}
def digest(d):return hashlib.sha256(json.dumps(d,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()

def compile_contract(intent, project):
    if intent.get('version')!=1:raise ValueError('unsupported intent version')
    settings=project['board']['design_settings']['rules'];classes={s['name']:s for s in project['net_settings']['classes']};paths=[];ids=set();endpoints=set()
    for row in intent['connections']:
        key=row['id'];pins=row['pads'];kind=row['class']
        if not isinstance(key,str) or not key or key in ids or len(pins)!=2 or len(set(pins))!=2 or tuple(sorted(pins)) in endpoints or kind not in CLASSES:raise ValueError('invalid or duplicate branch: '+str(key))
        ids.add(key);endpoints.add(tuple(sorted(pins)));src=classes[row['design_rule_class']]
        if not row.get('reason') or not row.get('layers') or len(set(row['layers']))!=len(row['layers']):raise ValueError('declare connection purpose and allowed layers')
        if type(row.get('max_vias'))!=int or row['max_vias']<0:raise ValueError('declare nonnegative integer branch via budget')
        if kind=='differential' and not row.get('mate_id'):raise ValueError('pair mate_id required')
        if kind=='kelvin' and not row.get('pickup_constraint'):raise ValueError('declare Kelvin terminal requirement')
        if kind in ('clock','crystal','memory','differential') and not row.get('reference_net'):raise ValueError('declare the actual return net')
        w=max(src['diff_pair_width'] if kind=='differential' else src['track_width'],row.get('trial_min_width_mm',0.))
        def positive(x):
            if type(x) not in (int,float) or not math.isfinite(x) or x<=0:raise ValueError('invalid process dimensions')
            return x
        item={**row,'width_mm':positive(max(w,settings['min_track_width'])),'clearance_mm':positive(max(src['clearance'],settings['min_clearance'])),'edge_mm':positive(settings['min_copper_edge_clearance']),'hole_mm':positive(settings['min_hole_clearance']),'via_diameter_mm':positive(max(src['via_diameter'],settings['min_via_diameter'])),'via_drill_mm':positive(max(src['via_drill'],settings.get('min_through_hole_diameter',0))),'minimum_annulus_mm':positive(settings['min_via_annular_width'])}
        if item['via_diameter_mm']<item['via_drill_mm']+2*item['minimum_annulus_mm']-1e-9:raise ValueError('via violates project annulus')
        if kind=='differential':item['pair_gap_mm']=positive(src['diff_pair_gap'])
        paths.append(item)
    by={p['id']:p for p in paths}
    for p in paths:
        if p['class']=='differential' and (p['mate_id'] not in by or by[p['mate_id']].get('mate_id')!=p['id']):raise ValueError('asymmetric differential pair')
    return paths

def profile(board,intent,child_intent=None):
    """Single call for branch corridors, pad escapes, owners and return evidence."""
    from .escape import load_native,EscapeIndex,check_escape,SearchBudget,pad_keys,project_escape_intent
    from .relationships import extract_native,evaluate_relationships
    board=Path(board);spec=json.loads(Path(intent).read_text()) if not isinstance(intent,dict) else intent
    proj=json.loads(board.with_suffix('.kicad_pro').read_text());out=observe(board,spec)
    g=load_native(board);idx=EscapeIndex(g);esc=[];rows=compile_contract(spec,proj);geometry_hash=g.metadata['sha256']
    if out['pcb_sha256']!=geometry_hash:raise ValueError('board changed between native observations')
    for r in rows:
        for name in r['pads']:
            keys=pad_keys(g,*name.rsplit(':',1))
            item={'branch':r['id'],'pad':name,'netclass':r['design_rule_class'],'width_mm':r['width_mm'],'return_status':'not_requested'}
            if len(keys)!=1:item.update(status='unknown',reason='ambiguous or absent land');esc.append(item);continue
            target=keys[0];opts={'allowed_layers':r['layers'],'allow_vias':r['max_vias']>0,'max_vias':r['max_vias'],'width_mm':r['width_mm'],'reference_net':r.get('reference_net')}
            def sample(o):
                ei,_=project_escape_intent(proj,r['design_rule_class'],g.pads[target].net,o)
                return check_escape(g,target,ei,SearchBudget(max_candidates=256,max_seconds=1.,max_witnesses=2),idx)
            result=sample(opts);item.update(status=result.status,local_witnesses=result.witnesses,reasons=result.reasons)
            if r.get('reference_net'):
                # A remote or same-face fill cannot stand in for the intended reference.
                layers=r.get('reference_layers',[])
                item['return_status']=sample({**opts,'require_reference':True,'reference_layers':layers}).status if layers else 'unknown'
                if not layers:item['return_reason']='Reference layers not declared; ground by name is insufficient.'
            esc.append(item)
    from shapely.geometry import LineString
    guides={g['id']:g for g in out['connections']};pairs=[]
    for r in rows:
        if r['class']!='differential' or r['id']>=r['mate_id']:continue
        a,b=guides[r['id']],guides[r['mate_id']];pair={'ids':[r['id'],r['mate_id']],'nominal_class_gap_mm':r['pair_gap_mm'],'status':'coupled_geometry_unresolved','impedance_verified':False}
        if a['status']==b['status']=='planar_witness' and a['layer']==b['layer']:
            l1,l2=LineString(a['xy_mm']),LineString(b['xy_mm'])
            pair.update(min_projected_edge_gap_mm=round(l1.distance(l2)-(a['width_mm']+b['width_mm'])/2,4),geometric_length_difference_mm=round(abs(l1.length-l2.length),4),status='individual_guides_measured_not_coupled_route')
        pairs.append(pair)
    # Optional diagnostic for a wide rail entering its OWN plated end pads.
    # Keep the primary local-escape/corridor results; this is not an ampacity waiver.
    from .plated_entry import observe_plated_entry
    from .channels import Element
    reservations=[(u['layer'],Element('reserved:'+u['id'],u['net'],LineString(u['xy_mm']).buffer(u['width_mm']/2+.003,quad_segs=12))) for u in guides.values() if u['status']=='planar_witness']
    referrals=[]
    for r in rows:
        if r['class']!='dc_distribution' or guides[r['id']]['status']=='planar_witness':continue
        keys=[pad_keys(g,*p.rsplit(':',1)) for p in r['pads']]
        if not all(len(v)==1 and g.pads[v[0]].through for v in keys):continue
        for layer in r['layers']:
            try:trial=observe_plated_entry(board,dict(r,layer=layer),reservations)
            except ValueError as exc:trial={'status':'no_referral_in_domain','reason':str(exc),'current_qualified':False}
            referrals.append({'id':r['id'],'layer':layer,**trial})
            if trial.get('witness'):break
    out['plated_entry_referrals']=referrals;out['differential_pairs']=pairs;out['local_escapes']=esc;out['remaining_process_checks']=['KiCad custom rules / actual routed copper','simultaneous differential pairing, return current and impedance','current density, barrel / copper drop and temperature']
    if child_intent:
        child=json.loads(Path(child_intent).read_text()) if not isinstance(child_intent,dict) else child_intent;snap=extract_native(board)
        if snap['sha256']!=geometry_hash:raise ValueError('board changed while evaluating children')
        out['child_intent_digest']=digest(child);out['children']=evaluate_relationships(snap,child)
    return out

def pending(row):
    if row['class']=='dc_distribution':
        return ['load_and_duty','current_density_and_via_barrels','drop_and_hotspot_on_actual_copper']
    if row['class']=='kelvin':return ['private_pickup_copper_cut','no_force_current_in_sense_branch']
    if row['class']=='differential':return ['coupled_corridor_and_skew','reference_continuity','stack_impedance']
    if row['class'] in ('clock','memory','crystal'):return ['reference_continuity','actual_timing_or_crystal_loop']
    if row['class']=='bypass':return ['supply_and_ground_loop_inductance']
    return ['routed_DRC']

def observe(board,intent):
    board=Path(board);project=board.with_suffix('.kicad_pro')
    if not project.is_file():raise ValueError('matching private board project required')
    spec=json.loads(Path(intent).read_text()) if not isinstance(intent,dict) else intent
    rows=compile_contract(spec,json.loads(project.read_text()));layout=read_native(board);held=[];out=[]
    # Critical roles first. Same-net Kelvin branch cannot be ranked like the force bus.
    for r in sorted(rows,key=lambda p:(p['class'] not in CRITICAL,p.get('priority',100),p['id'])):
        z=corridor(layout,r,held);z['remaining_gates']=pending(r)
        if z['status']=='layer_transfer_required' and r['max_vias']==0:z['status']='forbidden_layer_transfer'
        z['width_mm']=r['width_mm'];z['max_vias']=r['max_vias'];z['reason']=r['reason'];out.append(z)
    return dict(schema=1,pcb_sha256=layout['sha256'],project_sha256=file_sha(project),intent_digest=digest(spec),policy_digest=digest(rows),bounds_mm=list(layout['outline'].bounds),connections=out,scope='Hypothetical independent-board geometry, ordered swept corridors; not routed nets. DC path length is informational, not current qualification. Pair coupling, thermal and reference evidence remain separate.',release_admitted=False)

def compare(base,new):
    if base['policy_digest']!=new['policy_digest']:raise ValueError('not the same resolved process/branch intent')
    old={r['id']:r for r in base['connections']};cur={r['id']:r for r in new['connections']}
    if set(old)!=set(cur):raise ValueError('connection coverage changed')
    reg=[];improved=[];pending_ids=[];delta={}
    for key,r in old.items():
        v=cur[key]
        if r['net']!=v['net']:raise ValueError('electrical identity changed: '+key)
        if r['class'] in CRITICAL:
            if v['status']=='forbidden_layer_transfer' and r['status']!=v['status']:reg.append(key+': layer budget')
            if r['status']=='planar_witness' and v['status']!='planar_witness':reg.append(key+': lost swept corridor')
            if r['status']!='planar_witness' and v['status']=='planar_witness':improved.append(key)
            if v['status']=='planar_witness' and r['status']=='planar_witness':
                diff=round(v['length_mm']-r['length_mm'],4);delta[key]=diff
                if diff>.001:reg.append(key+': longer measured witness')
                if diff<-.001:improved.append(key)
            if v['status']!='planar_witness':pending_ids.append(key)
    if ('local_escapes' in base)!=('local_escapes' in new) or base.get('child_intent_digest')!=new.get('child_intent_digest'):raise ValueError('observer coverage changed')
    if 'local_escapes' in base:
        before={(r['branch'],r['pad']):r for r in base['local_escapes']};after={(r['branch'],r['pad']):r for r in new['local_escapes']}
        if before.keys()!=after.keys():raise ValueError('escape coverage changed')
        for k,u in before.items():
            for field in ('status','return_status'):
                if u[field]=='legal' and after[k][field]!='legal':reg.append('/'.join(k)+': lost '+field)
    if 'children' in base:
        def child_results(x):return {r['id']:r['status'] for r in x['children']['relationships']}
        before,after=child_results(base),child_results(new)
        if before.keys()!=after.keys():raise ValueError('relationship coverage changed')
        for k,v in before.items():
            if v=='within_declared_limits' and after[k]!=v:reg.append(k+': lost child constraint')
            if v!='within_declared_limits' and after[k]=='within_declared_limits':improved.append(k)
    return dict(source=base['pcb_sha256'],candidate=new['pcb_sha256'],protected_geometry_regressions=reg,improved=improved,unresolved=pending_ids,length_delta_mm=delta,no_sampled_regressions=not reg,qualified_for_routing=False,release_admitted=False)

def main(argv=None):
    ap=argparse.ArgumentParser(description=__doc__);sub=ap.add_subparsers(dest='cmd',required=True)
    for cmd in ('observe','compare'):
        p=sub.add_parser(cmd);p.add_argument('first');p.add_argument('second');p.add_argument('--out')
    a=ap.parse_args(argv)
    out=observe(a.first,a.second) if a.cmd=='observe' else compare(*[json.loads(Path(f).read_text()) for f in (a.first,a.second)])
    raw=json.dumps(out,indent=2,allow_nan=False)+'\n'
    if a.out:Path(a.out).write_text(raw)
    else:print(raw,end='')
if __name__=='__main__':main()
