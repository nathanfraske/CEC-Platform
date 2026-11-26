"""Native whole-cell placement controls. All writes create a new private sibling project."""
import json,math,re,os,shutil,subprocess
from pathlib import Path
from shapely import affinity
from shapely.geometry import Point
from shapely.geometry import box
from shapely.ops import unary_union
from .channels import polyset,file_sha
from .relationships import extract_native,evaluate_relationships,propose_templates

def copy_project(source,d):
    """Rebase local libraries, retain project/ERC setting and every schematic sheet."""
    d=Path(d);src=Path(source).resolve()
    if d.exists():raise FileExistsError(d)
    d.mkdir(parents=True)
    for f in src.parent.iterdir():
        if f.suffix in ('.kicad_sch','.kicad_sym','.kicad_pro','.kicad_dru'):shutil.copy2(f,d/f.name)
        if f.name in ('fp-lib-table','sym-lib-table'):
            t=re.sub(r'\$\{KIPRJMOD\}/([^"\n]+)',lambda m:'${KIPRJMOD}/'+os.path.relpath((f.parent/m[1]).resolve(),d),f.read_text());(d/f.name).write_text(t)
    return d/src.name

def shapes(f,k):
    pads=[];thru=[]
    for p in f.Pads():
        g=polyset(p.GetEffectivePolygon(k.F_Cu if p.IsOnLayer(k.F_Cu) else k.B_Cu))
        if p.GetDrillSize().x:thru.append(g)
        if p.GetAttribute()!=k.PAD_ATTRIB_NPTH:pads.append(g)
    pads=unary_union(pads);body=polyset(f.GetCourtyard(f.GetLayer()))
    opposite=polyset(f.GetCourtyard(k.F_Cu if f.IsFlipped() else k.B_Cu))
    if not opposite.is_empty:thru.append(opposite)
    return {'side':f.IsFlipped(),'body':unary_union([pads,body]),'pads':pads,'thru':unary_union(thru)}

def safe_layout(b,k):
    if list(b.GetTracks()) or any(not z.GetIsRuleArea() for z in b.Zones()):
        raise ValueError('Placement materialization requires an unrouted private board. Use a routed bulk-edit transaction otherwise.')
    ed=k.SHAPE_POLY_SET()
    if not b.GetBoardPolygonOutlines(ed,False):raise ValueError('board outline invalid')
    return polyset(ed)

def check_pose(shape,others,inside,guards,clearance):
    if not inside.covers(shape['pads']):return False
    if any(shape['body'].intersects(z) for z in guards[shape['side']]):return False
    for other in others:
        if shape['side']==other['side']:
            if shape['body'].distance(other['body'])<clearance:return False
        elif ((not other['thru'].is_empty and shape['body'].distance(other['thru'])<clearance)
              or (not shape['thru'].is_empty and shape['thru'].distance(other['body'])<clearance)):return False
    return True

def materialize(source,out,op):
    import pcbnew as k
    src=Path(source).resolve();before=file_sha(src)
    if op.get('source_sha256')!=before:raise ValueError('stale or missing board identity')
    b=k.LoadBoard(str(src));outline=safe_layout(b,k)
    fs={f.GetReference():f for f in b.GetFootprints()};geom={r:shapes(f,k) for r,f in fs.items()}
    def pins(board):
        return sorted((f.GetReference(),f.GetFPIDAsString(),p.GetNumber(),p.GetNetname()) for f in board.GetFootprints() for p in f.Pads())
    baseline=pins(b);project=json.loads(src.with_suffix('.kicad_pro').read_text());rules=project['board']['design_settings']['rules']
    edge=max(float(rules['min_copper_edge_clearance']),float(op.get('edge_margin_mm',0)));inside=outline.buffer(-edge+.000001)
    clearance=max(.01,op.get('courtyard_gap_mm',.1));guards={side:[polyset(z.Outline()) for z in b.Zones() if z.GetIsRuleArea() and z.GetDoNotAllowFootprints() and z.IsOnLayer(ly)] for side,ly in ((False,k.F_Cu),(True,k.B_Cu))}
    for keep in op.get('external_guards',[]):
        x,y,X,Y=keep['bounds_mm']
        if not (x<X and y<Y and keep.get('reason') and keep.get('faces') and all(f in ('F','B') for f in keep['faces'])):raise ValueError('bad occupied-volume projection')
        gap=float(keep.get('margin_mm',0))
        if not math.isfinite(gap) or gap<0:raise ValueError('bad occupied-volume margin')
        for face in keep['faces']:guards[face=='B'].append(box(x-gap,y-gap,X+gap,Y+gap))
    mode=op['operation'];changes={};fail=[];poses=op.get('poses',{});refs=op.get('refs',list(poses));grid=float(op.get('grid_mm',.25));span=float(op.get('radius_mm',3.))
    if not 0<grid<=2 or not 0<=span<=20 or not refs or len(refs)!=len(set(refs)) or any(r not in fs for r in refs):raise ValueError('invalid refs/grid/search domain')
    if mode not in {'template','repair'}:raise ValueError('unsupported operation')
    if mode=='template' and (set(poses)!=set(refs) or any(poses[r]['face']!=('B' if fs[r].IsFlipped() else 'F') for r in refs)):raise ValueError('template face or member mismatch')
    if mode=='template':
        # Simultaneous intent: all old member positions become vacant together.
        for r in refs:geom.pop(r)
    for r in sorted(refs,key=lambda q:(-shapes(fs[q],k)['body'].area,q)):
        f=fs[r];p=f.GetPosition();orig=[p.x/1e6,p.y/1e6,f.GetOrientationDegrees()];geom.pop(r,None)
        if mode=='template':
            pose=poses[r];xx,yy=pose['origin'];trial=[(xx,yy,-pose['angle_deg'])]
        else:
            n=int(math.ceil(span/grid));target=op.get('targets',{}).get(r,orig)[:2]
            if not all(math.isfinite(v) for v in target):raise ValueError('invalid target')
            def options():
                yield tuple(orig)
                for i in range(-n,n+1):
                    for j in range(-n,n+1):
                        xy=[(round(target[0]/grid)+i)*grid,(round(target[1]/grid)+j)*grid]
                        if math.dist(xy,target)>span+1e-7:continue
                        for dt in op.get('rotations_deg',[0]):yield (*xy,orig[2]+dt)
            trial=sorted(set(options()),key=lambda p:(math.dist(p[:2],target)+.003*abs(p[2]-orig[2]),p))
        prepared={};success=False
        for x,y,angle in trial:
            if angle not in prepared:
                f.SetOrientationDegrees(angle);prepared[angle]=shapes(f,k)
            s={t:(affinity.translate(g,x-orig[0],y-orig[1]) if t!='side' else g) for t,g in prepared[angle].items()}
            if not check_pose(s,geom.values(),inside,guards,clearance):continue
            f.SetOrientationDegrees(angle);f.SetPosition(k.VECTOR2I(round(x*1e6),round(y*1e6)));geom[r]=s;changes[r]={'before':orig,'after':[x,y,angle]};success=True;break
        if not success:
            f.SetOrientationDegrees(orig[2]);geom[r]=shapes(f,k);fail.append(r)
    if fail:raise ValueError('no simultaneous legal proposal in search budget: '+str(fail))
    if pins(b)!=baseline:raise ValueError('placed pin/net identity changed')
    dst=copy_project(src,Path(out));k.SaveBoard(str(dst),b)
    if file_sha(src)!=before or pins(k.LoadBoard(str(dst)))!=baseline:raise ValueError('source/native connectivity mismatch')
    drc=dst.parent/'drc.json'
    subprocess.run(['kicad-cli','pcb','drc','--schematic-parity','--refill-zones','--format','json','-o',str(drc),str(dst)],check=True,capture_output=True)
    d=json.loads(drc.read_text());receipt={'source_sha256':before,'candidate_sha256':file_sha(dst),'poses_native':changes,'operation':op,'layout_errors':sum(v['severity']=='error' for v in d['violations']),'opens':len(d['unconnected_items']),'parity':len(d.get('schematic_parity',[])),'native_drc_sha256':file_sha(drc),'release_admitted':False}
    (dst.parent/'placement-receipt.json').write_text(json.dumps(receipt,indent=2));return receipt

def templates(source,intent):
    snap=extract_native(source);return {'source_sha256':snap['sha256'],**propose_templates(snap,intent)}
