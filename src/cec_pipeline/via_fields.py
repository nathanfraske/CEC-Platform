"""Read-only placement advisors from solved, board-pinned electrical/thermal fields."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile
import numpy as np


def check(ok, message):
    if not ok:
        raise ValueError(message)


def digest(p):
    with Path(p).open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest() if hasattr(hashlib,'file_digest') else hashlib.sha256(f.read()).hexdigest()


def bound(spec, root, sandbox=None):
    p=(root/spec['path']).resolve(strict=True)
    check(sandbox is None or p.is_relative_to(sandbox),'input outside tool workspace')
    check(p.is_file() and p.stat().st_size<=320*1024**2 and digest(p)==spec['sha256'],'file identity or size mismatch: '+p.name)
    return p


def packet(path, keys):
    with ZipFile(path) as z:
        check(sum(i.file_size for i in z.infolist())<=384*1024**2,'field pack too large')
    with np.load(path,allow_pickle=False) as z:
        return {k:z[k] for k in keys}


def axes(z):
    x,y=z['x'],z['y']
    for axis in (x,y):
        check(axis.ndim==1 and axis.dtype.kind in 'fiu' and len(axis)>=2 and np.isfinite(axis).all() and (np.diff(axis.astype(float))>0).all()
              and np.allclose(np.diff(axis),axis[1]-axis[0],rtol=1.e-6),'regular increasing native grid required')
    check(len(x)*len(y)<=400000,'bounded native field dimensions required')
    return x,y


def nearest(x,y,point):
    px,py=np.asarray(point)/1.e6  # Workbench directions/coordinates are native nm.
    check(x[0]-(x[1]-x[0])/2<=px<=x[-1]+(x[1]-x[0])/2 and y[0]-(y[1]-y[0])/2<=py<=y[-1]+(y[1]-y[0])/2,
          'site outside field')
    return int(np.argmin(abs(y-py))),int(np.argmin(abs(x-px)))


class Electrical:
    def __init__(self,z,meta,net,ids):
        self.x,self.y=axes(z); nx,ny=len(self.x),len(self.y)
        step=self.x[1]-self.x[0]
        check(np.isclose(step,meta['pitch_mm']) and np.isclose(step,self.y[1]-self.y[0]),'pitch mismatch')
        self.factor=float(meta['frozen_80C_factor']) if 'frozen_80C_factor' in meta else float(meta['resistivity_multiplier'])
        check(np.isfinite(self.factor) and self.factor>0,'bad resistivity factor')
        check(meta.get('net',net)==net and meta.get('accounting',{}).get('energy_conserved') is True
              and meta['accounting'].get('omitted_terminal_nodes')==0,'unresolved electrical field')
        self.ids=ids;nodes=z['nodes'];V,R,a,b,edge=[z[k] for k in ('V','R','a','b','layer')]
        check(V.ndim==1 and V.dtype.kind in 'fiu' and nodes.ndim==2 and nodes.shape==(len(V),2)
              and nodes.dtype.kind in 'iu' and np.isfinite(V).all(),'invalid nodes')
        la,cell=nodes.T
        check(np.isin(la,ids).all() and (cell>=0).all() and (cell<nx*ny).all(),'unmapped electrical layer or cell')
        check(a.shape==b.shape==R.shape==edge.shape and a.ndim==1 and a.dtype.kind in 'iu' and b.dtype.kind in 'iu'
              and len(R) and min(a.min(),b.min())>=0 and max(a.max(),b.max())<len(V)
              and edge.dtype.kind in 'iu' and R.dtype.kind in 'fiu'
              and np.isfinite(R).all() and (R>0).all(),'invalid electrical edges')
        sheet=edge!=-1
        check(np.isin(edge[sheet],ids).all() and (la[a[sheet]]==edge[sheet]).all()
              and (la[b[sheet]]==edge[sheet]).all(),'sheet edge assigned to wrong layer')
        P=(V[a]-V[b])**2/R
        check(np.isclose(P.sum(),meta['accounting']['joule_W'],rtol=1e-6,atol=1.e-12),'field energy does not match receiver')
        self.volts={}; self.heat={}
        for lid in ids:
            use=la==lid
            check(np.unique(cell[use]).size==use.sum(),'duplicate copper cell')
            arr=np.full(nx*ny,np.nan);arr[cell[use]]=V[use]*1000*self.factor
            self.volts[lid]=arr.reshape(ny,nx)
            use=edge==lid; q=P[use]*self.factor*500/step**2
            self.heat[lid]=(np.bincount(cell[a[use]],q,minlength=nx*ny)+np.bincount(cell[b[use]],q,minlength=nx*ny)).reshape(ny,nx)

    def sample(self,pt,layers,inner,outer):
        iy,ix=nearest(self.x,self.y,pt)
        volts=[self.volts[l][iy,ix] for l in layers if np.isfinite(self.volts[l][iy,ix])]
        # Include zero-copper cells in the projected area average. Ignore the old via's own hole by sampling a ring.
        x,y=np.asarray(pt)/1e6; mx=abs(self.x-x)<=outer;my=abs(self.y-y)<=outer
        r2=(self.y[my,None]-y)**2+(self.x[None,mx]-x)**2
        mask=(r2>=inner**2)&(r2<=outer**2);check(mask.any(),'empty sampling ring')
        local=sum(arr[np.ix_(my,mx)][mask].mean() for l,arr in self.heat.items() if l in layers)
        return (float(np.ptp(volts)) if len(volts)>=2 else None),float(local)


class Thermal:
    def __init__(self,z,mapping):
        self.x,self.y=axes(z);self.T=z['board_C'];self.mapping=mapping
        check(self.T.ndim==3 and self.T.dtype.kind in 'fiu' and self.T.shape[1:]==(len(self.y),len(self.x)) and
              all(type(i) is int and 0<=i<len(self.T) for i in mapping.values()) and
              len(set(mapping.values()))==len(mapping),'thermal layer mapping required')

    def sample(self,pt,layers):
        iy,ix=nearest(self.x,self.y,pt);v=[self.T[self.mapping[l],iy,ix] for l in layers]
        check(np.isfinite(v).all(),'missing local temperature')
        return float(np.max(v)),float(np.ptp(v))


def rank(rows):
    """Keep nondominated electrical/thermal/route tradeoffs, not a fabricated combined physical score."""
    def metrics(r):return r['worst_electrical_proxy'],r['thermal_proxy_K'],-r['added_route_mm'],-r['antipad_layer_count']
    for r in rows:
        a=metrics(r)
        r['pareto']=not any(all(x>=y for x,y in zip(metrics(o),a)) and any(x>y for x,y in zip(metrics(o),a)) for o in rows)
    return sorted(rows,key=lambda r:(not r['pareto'],-r['worst_electrical_proxy'],-r['thermal_proxy_K'],r['added_route_mm'],r['at_nm']))
