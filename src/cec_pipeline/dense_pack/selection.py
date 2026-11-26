"""A frontier supplies alternatives; explicit electrical/mechanical vetoes beat area."""
from pathlib import Path
import json,math
from .workbench import compare
def rank(spec):
    """Rank paired *measured* profiles. No change-provider measurements can be inherited."""
    def read(path):return json.loads(Path(path).read_text())
    base={name:read(path) for name,path in spec['baselines'].items()};rows=[]
    if not base:raise ValueError('at least one board is required')
    for entry in spec['candidates']:
        if entry['boards'].keys()!=base.keys():raise ValueError('stack membership changed')
        failures=[];pending=[];passed=0;bounds=[];hashes={}
        for name,files in entry['boards'].items():
            obs=read(files['profile']);gate=compare(base[name],obs);hashes[name]=obs['pcb_sha256']
            failures.extend(name+': '+v for v in gate['protected_geometry_regressions']);passed+=len(gate['improved'])
            from .channels import file_sha
            if file_sha(files['pcb'])!=hashes[name]:raise ValueError('profile is stale: '+name)
            # Run a fresh native DRC; do not accept an unrelated clean JSON as evidence.
            import tempfile,subprocess
            with tempfile.TemporaryDirectory() as tmp:
                dst=Path(tmp)/'drc.json'
                subprocess.run(['kicad-cli','pcb','drc','--schematic-parity','--refill-zones','--format','json','-o',str(dst),str(files['pcb'])],check=True,capture_output=True)
                if file_sha(files['pcb'])!=hashes[name]:raise ValueError('source changed during native DRC')
                dr=read(dst)
            if any(v['severity']=='error' for v in dr['violations']) or dr.get('schematic_parity'):failures.append(name+': native DRC/parity')
            if len(dr['unconnected_items'])>spec['max_opens'][name]:failures.append(name+': new native opens')
            pending.extend(name+': '+v for v in gate['unresolved'])
            # All shared stack coordinates must have a declared rigid assembly frame.
            bx,by,X,Y=obs['bounds_mm'];a,b,c,d,tx,ty=files['frame']
            if any(not math.isfinite(v) for v in (a,b,c,d,tx,ty)) or abs(a*a+c*c-1)>1e-8 or abs(b*b+d*d-1)>1e-8 or abs(a*b+c*d)>1e-8:raise ValueError('not a rigid registration')
            bounds.extend((a*x+b*y+tx,c*x+d*y+ty) for x in (bx,X) for y in (by,Y))
        w=max(x for x,y in bounds)-min(x for x,y in bounds);h=max(y for x,y in bounds)-min(y for x,y in bounds)
        if 'mechanical' in entry:
            m=read(entry['mechanical'])
            if m['boards']!=hashes:raise ValueError('mechanical evidence belongs to another pair')
            # Consumers bind receipt hashes at independent capture, not just a boolean.
            if file_sha(m['case_report'])!=m['case_sha256']:raise ValueError('case receipt changed')
            receipt=read(m['case_report'])
            if file_sha(receipt['source'])!=receipt['source_sha256'] or file_sha(m['scene_input'])!=m['scene_input_sha256']:raise ValueError('assembly capture changed')
            scene=read(m['scene_input'])
            if any(file_sha(scene[key]['native_candidate'])!=value for key,value in hashes.items()):raise ValueError('capture identifies different native inputs')
            if not receipt['submitted_geometry_pass']:failures.append('closed mechanical replay')
        else:pending.append('fresh paired mechanical replay missing')
        rows.append({'id':entry['id'],'stack_mm':[round(w,4),round(h,4)],'stack_area_mm2':round(w*h,4),'failures':failures,'pending':pending,'improvements':passed,'no_sampled_regressions':not failures,'release_admitted':False})
    return sorted(rows,key=lambda r:(bool(r['failures']),'fresh paired mechanical replay missing' in r['pending'],r['stack_area_mm2'],-r['improvements'],r['id']))
