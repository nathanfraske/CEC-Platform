"""Diff the saved native zone copper before/after a via trial. Default: allow no change.

Permission is a net, layer list and explicit local circular window, not a whole-net
exemption. This receiver is intentionally independent of the placement preflight.
"""
from __future__ import annotations
import argparse,hashlib,json,math,re
from pathlib import Path
from .via_fields import check,digest


def receive(before,after,policy):
    import pcbnew as p
    before,after=Path(before),Path(after)
    check(isinstance(policy,dict) and policy['schema']=='cec.via_fill_policy.v1','invalid fill policy schema')
    check(all(isinstance(policy.get(k),str) and re.fullmatch(r'[0-9a-f]{64}',policy[k])
              for k in ('before_sha256','after_sha256')),'exact SHA256 pins required')
    check(policy['before_sha256']==digest(before)
          and policy['after_sha256']==digest(after),'fill guard needs exact board identities')
    boards=[p.LoadBoard(str(q)) for q in (before,after)]
    layers=[[b.GetLayerName(l) for l in b.GetEnabledLayers().CuStack()] for b in boards]
    check(layers[0]==layers[1],'stack/layer names changed')
    check(isinstance(policy['windows'],list),'windows must be an explicit list')
    wins={}
    for w in policy['windows']:
        rad=w['radius_mm'];at=w['at_nm']
        check(not isinstance(rad,bool) and isinstance(rad,(int,float)) and math.isfinite(rad) and
              0<rad<=5 and isinstance(at,list) and len(at)==2 and
              all(type(i)==int and abs(i)<=2_000_000_000 for i in at),'invalid local disk')
        check(isinstance(w['net'],str) and w['net'].strip() and isinstance(w['layers'],list) and
              all(isinstance(l,str) for l in w['layers']) and len(set(w['layers']))==len(w['layers']) and
              set(w['layers'])<=set(layers[0]) and len(w['layers'])>0,'invalid window net or layers')
        for l in w['layers']:
            q=p.SHAPE_POLY_SET();p.SHAPE_CIRCLE(p.VECTOR2I(*at),round(rad*1e6)).TransformToPolygon(q,1000,p.ERROR_INSIDE)
            wins.setdefault((w['net'],l),p.SHAPE_POLY_SET()).BooleanAdd(q)
    def unions(b):
        out={}
        for z in b.Zones():
            if z.GetIsRuleArea():continue
            check(z.IsFilled(),'unfilled candidate or parent')
            for lid in z.GetLayerSet().CuStack():
                key=z.GetNetname(),b.GetLayerName(lid)
                out.setdefault(key,p.SHAPE_POLY_SET()).BooleanAdd(z.GetFilledPolysList(lid))
        return out
    a,b=map(unions,boards);rows=[]
    for key in sorted(a.keys()|b.keys()):
        old=a.get(key,p.SHAPE_POLY_SET());new=b.get(key,p.SHAPE_POLY_SET())
        row=dict(net=key[0],layer=key[1])
        for name,s,t in [('lost',old,new),('gained',new,old)]:
            delta=s.CloneDropTriangulation();delta.BooleanSubtract(t)
            row[name+'_mm2']=delta.Area()/1e12
            if key in wins:delta.BooleanSubtract(wins[key])
            row['outside_'+name+'_mm2']=delta.Area()/1e12
            if delta.Area():
                bb=delta.BBox()
                row['outside_'+name+'_bounds_nm']=[bb.GetLeft(),bb.GetTop(),bb.GetRight(),bb.GetBottom()]
                row['outside_'+name+'_outline_count']=delta.OutlineCount()
        if row['lost_mm2'] or row['gained_mm2']:rows.append(row)
    ok=not any(row['outside_gained_mm2'] or row['outside_lost_mm2'] for row in rows)
    check(digest(before)==policy['before_sha256'] and digest(after)==policy['after_sha256'],'board changed during receiving')
    return dict(schema='cec.via_native_fill_delta.v1',ok=ok,before_sha256=policy['before_sha256'],
                after_sha256=policy['after_sha256'],changes=rows,release_authority=False,
                policy_sha256=hashlib.sha256(json.dumps(policy,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest(),
                receiver_sha256=digest(Path(__file__)),native_version=p.GetBuildVersion(),
                comparison='native union of saved fill by net/layer; exact Boolean difference outside inscribed disks',
                permitted_outside_area_mm2=0,
                scope='saved filled zones only; does not replace trace/pad identity, stable refill or DRC')


def main():
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('before','after','policy'):p.add_argument(name,type=Path)
    p.add_argument('--output',type=Path);a=p.parse_args()
    result=receive(a.before,a.after,json.loads(a.policy.read_text()))
    text=json.dumps(result,indent=2,allow_nan=False)
    if a.output:
        with a.output.open('x') as f:f.write(text+'\n')
    else:print(text)
    return 0 if result['ok'] else 1

if __name__=='__main__':raise SystemExit(main())
