"""Manufactured copper fields: two sheets, explicit barrel links, no hardware ratings."""
import json
from pathlib import Path
import types

import numpy as np
import pytest

from cec_pipeline import via_fields as vf
from cec_pipeline.via_planner import plan


def fields():
    y, x = np.indices((5, 5))
    v = np.concatenate((.001*(2*x + 1).ravel(), .001*x.ravel()))
    cells = np.arange(25)
    first = cells[cells % 5 < 4]
    a = np.r_[first, first+25, cells]
    b = np.r_[first+1, first+26, cells+25]
    edge = np.r_[np.zeros(20, int), np.full(20, 2), np.full(25, -1)]
    z = dict(x=np.arange(5.), y=np.arange(5.), V=v, R=np.ones(len(a)), a=a, b=b, layer=edge,
             nodes=np.column_stack((np.repeat([0, 2], 25), np.tile(cells, 2))))
    m = dict(net="return", case_id="load", pitch_mm=1., resistivity_multiplier=1.,
             layer_names={"0":"top","2":"bottom"},
             accounting=dict(energy_conserved=True, omitted_terminal_nodes=0,
                             joule_W=float(np.square(v[a]-v[b]).sum())))
    return z, m


def test_sheet_heat_excludes_barrels_voltage_uses_native_layer_ids():
    z, m = fields()
    f = vf.Electrical(z, m, "return", [0, 2])
    dv, density = f.sample([2000000, 2000000], [2,0], 0., .1)
    assert dv == pytest.approx(3.)
    assert density == pytest.approx(.005)  # 4 + 1 microwatts per mm²
    assert f.sample([2000000, 2000000], [0], 0., .1)[0] is None
    with pytest.raises(ValueError, match="outside field"):
        f.sample([8000000, 2000000], [0,2], 0., .1)


@pytest.mark.parametrize("fault",["energy","layer","thermal-map","void","duplicate","float-endpoint"])
def test_refuse_malformed_fields(fault):
    z,m=fields()
    with pytest.raises(ValueError):
        if fault=="thermal-map":
            vf.Thermal(dict(x=z["x"], y=z["y"], board_C=np.zeros((3,5,5))),{0:True,2:2})
        elif fault=="void":
            t=vf.Thermal(dict(x=z["x"],y=z["y"],board_C=np.full((3,5,5),np.nan)),{0:0,2:2})
            t.sample([0,0],[0,2])
        else:
            if fault=="energy": m["accounting"]["joule_W"] *= 2
            if fault=="layer": z["layer"][0]=2
            if fault=="duplicate": z["nodes"][0]=z["nodes"][1]
            if fault=="float-endpoint": z["a"]=z["a"].astype(float)
            vf.Electrical(z,m,"return",[0,2])


def spec(p):
    return {"path":p.name, "sha256":vf.digest(p)}


def fixture(root, monkeypatch):
    import pcbnew
    from cec_pipeline import via_sites
    board=root/"board";board.write_bytes(b"manufactured geometry")
    class Sites:
        net="return";layers=[0,2];start=[0,0]
        def __init__(self,*args): pass
        def site(self,pt):
            if pt[0]==3000000: return {"blocked":"protected copper"}
            return dict(contact_layers=[0,2] if pt[0]!=1000000 else [0], added_route_mm=0.,
                        antipad_layer_count=0, operations=[])
    monkeypatch.setattr(pcbnew,"LoadBoard",lambda p:types.SimpleNamespace(GetLayerName={0:"top",2:"bottom"}.__getitem__))
    monkeypatch.setattr(via_sites,"NativeSites",Sites)
    z,m=fields();g=root/"g.npz";np.savez(g,**z)
    t=root/"t.npz";np.savez(t,x=z["x"],y=z["y"],board_C=np.array([np.full((5,5),x) for x in [31.,33.,35.]]))
    dump=lambda n,v:(root/n).write_text(json.dumps(v))
    def jspec(n,v):
        dump(n,v);return spec(root/n)
    pin=spec(board)["sha256"];slices={"top":0,"bottom":2}
    electrical=jspec("electrical.json",dict(m,board_sha256=pin,graph_sha256=spec(g)["sha256"]))
    thermal=jspec("thermal.json",dict(board_sha256=pin,field_sha256=spec(t)["sha256"],case_id="warm",copper_slices=slices))
    r=dict(schema="cec.via_plan.v1",mode="add",template_uuid="fixture",board=spec(board),field_net="return",
           clearance_mm=.2,field_layers=["bottom","top"],ring_radii_mm=[0.,.1],limit=2,native_screen_limit=8,
           sites_nm=[[i*1000000,2000000] for i in (1,2,3,4)],
           cases=[dict(id="load",net="return",graph=spec(g),receipt=electrical)],
           thermal_reference=dict(id="warm",field=spec(t),receipt=thermal,copper_slices=slices))
    return r


def test_native_screen_and_mcp_binding(tmp_path,monkeypatch):
    from cec_campaign.workbench import Workbench
    from cec_campaign.protocol import dispatch
    r=fixture(tmp_path,monkeypatch);p=tmp_path/"request.json";p.write_text(json.dumps(r))
    wb=Workbench.__new__(Workbench);wb.workspace=tmp_path
    out=dispatch(wb,"via_plan",{"manifest":p.name,"expected_sha256":vf.digest(p)})
    assert out["release_authority"] is False
    assert out["sampling"]=={"requested":4,"positive_proxy":4,"native_screened":4,"eligible":2}
    assert out["trials"][0]["at_nm"]==[4000000,2000000]
    assert out["trials"][0]["thermal_proxy_K"]==4 and out["trials"][0]["pareto"]
    with pytest.raises(ValueError): wb.via_plan(p.name, "0"*64)
    with pytest.raises(ValueError): wb.via_plan(str(p), vf.digest(p))


@pytest.mark.parametrize("fault",["foreign-graph","thermal-case","wrong-net","stale-file","escape","repeat"])
def test_pinned_case_and_workspace_fail_closed(tmp_path,monkeypatch,fault):
    root=tmp_path/"campaign";root.mkdir()
    r=fixture(root,monkeypatch)
    if fault=="foreign-graph":r["cases"][0]["id"]="other"
    if fault=="wrong-net":r["cases"][0]["net"]="battery"
    if fault=="thermal-case":r["thermal_reference"]["id"]="other"
    if fault=="stale-file":(root/"t.npz").write_bytes(b"changed")
    if fault=="escape":
        foreign=tmp_path/"foreign";foreign.write_bytes((root/"board").read_bytes())
        r["board"]["path"]="../foreign"
    if fault=="repeat":r["sites_nm"].append(r["sites_nm"][0])
    p=root/"request.json";p.write_text(json.dumps(r))
    with pytest.raises(ValueError):plan(p,sandbox=root)


def test_pareto_does_not_hide_shorter_route():
    def row(e,t,mm):return dict(worst_electrical_proxy=e,thermal_proxy_K=t,added_route_mm=mm,
                                antipad_layer_count=0,at_nm=[0,0])
    a,b,c=row(10,4,2),row(8,4,0),row(7,2,3)
    assert [r["pareto"] for r in vf.rank([c,b,a])]==[True,True,False]
