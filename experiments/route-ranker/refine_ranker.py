"""Continue a portable ranker against board-family validation cases."""
from argparse import ArgumentParser
from hashlib import sha256
import json
from pathlib import Path
import socket
from time import perf_counter

import numpy as np
import torch
from torch import nn

from bench_corpus import assess
from geometry import FEATURES, cost_baselines, predict


def fit_variant(data, initial, variant, device):
    name, lr, hard, distill, seed, epochs = variant
    torch.manual_seed(seed)
    w=len(initial["bias0"])
    net=nn.Sequential(nn.Linear(len(FEATURES),w),nn.ReLU(),nn.Linear(w,w),nn.ReLU(),
                      nn.Linear(w,1)).to(device)
    linear=[layer for layer in net if isinstance(layer,nn.Linear)]
    def array(v):
        return torch.as_tensor(v,device=device)
    with torch.no_grad():
        for i,layer in enumerate(linear):
            layer.weight.copy_(array(initial[f"weight{i}"]))
            layer.bias.copy_(array(initial[f"bias{i}"]))
    x=array(np.clip((data["train_x"]-initial["mean"])/initial["scale"],-6,6))
    grade=array(data["train_grade"])
    allow=array(data["train_allowed"].astype(bool))
    teacher=array(predict(data["train_x"],initial))
    # For solvable cases the loss focuses on the most competitive failing
    # choice. The listwise term retains quality ordering among legal paths.
    valid=allow.any(dim=1)
    optim=torch.optim.AdamW(net.parameters(),lr=lr,weight_decay=.003)
    scheduler=torch.optim.lr_scheduler.CosineAnnealingLR(optim,epochs,eta_min=lr*.20)
    start=perf_counter()
    for _ in range(epochs):
        for ids in torch.randperm(len(x),device=device).split(96):
            current=net(x[ids]).squeeze(-1)
            legal=allow[ids]
            target=grade[ids].softmax(dim=1)
            list_loss=-(target*current.log_softmax(dim=1)).sum(dim=1).mean()
            crossed=current.masked_fill(~legal,-50.).amax(dim=1)
            fail=current.masked_fill(legal,-50.).amax(dim=1)
            margin=nn.functional.softplus(fail-crossed+.35)
            margin=(margin*valid[ids]).sum()/valid[ids].sum().clamp_min(1)
            residual=current-current.mean(dim=1,keepdim=True)
            guide=teacher[ids]-teacher[ids].mean(dim=1,keepdim=True)
            distill_loss=nn.functional.smooth_l1_loss(residual,guide)
            optim.zero_grad(set_to_none=True)
            (list_loss+hard*margin+distill*distill_loss).backward()
            optim.step()
        scheduler.step()
    if str(device).startswith("xpu"):
        torch.xpu.synchronize(device)
    weights={field:initial[field] for field in ("mean","scale","features")}
    for i,layer in enumerate(linear):
        weights[f"weight{i}"]=layer.weight.detach().cpu().numpy()
        weights[f"bias{i}"]=layer.bias.detach().cpu().numpy()
    return weights,dict(name=name,epochs=epochs,seconds=perf_counter()-start,
                        hard_loss=hard,teacher_loss=distill,seed=seed,lr=lr)


def blend(a,b,fraction):
    """Fold an output blend of two same-normalizer models into one NPZ."""
    for key in ("features","mean","scale"):
        if not np.array_equal(a[key],b[key]):
            raise ValueError("The models use different feature normalizers")
    left,right=len(a["bias0"]),len(b["bias0"])
    middle=np.zeros((left+right,left+right),dtype=np.float32)
    middle[:left,:left]=a["weight1"]
    middle[left:,left:]=b["weight1"]
    return {k:a[k] for k in ("features","mean","scale")} | {
        "weight0":np.concatenate((a["weight0"],b["weight0"])),
        "bias0":np.concatenate((a["bias0"],b["bias0"])),
        "weight1":middle,
        "bias1":np.concatenate((a["bias1"],b["bias1"])),
        "weight2":np.concatenate(((1-fraction)*a["weight2"],fraction*b["weight2"]),axis=1),
        "bias2":(1-fraction)*a["bias2"]+fraction*b["bias2"],
    }


def report(data, split, values):
    all_cases=np.ones(len(values),dtype=bool)
    result={"all":assess(values,data,split,all_cases)}
    for field in ("kind","domain"):
        for name in sorted(set(data[split+"_"+field])):
            result[field+"/"+name]=assess(values,data,split,data[split+"_"+field]==name)
    return result


def main():
    p=ArgumentParser(description=__doc__)
    for name in ("corpus","prior","out"):
        p.add_argument(name,type=Path)
    p.add_argument("--device",default="xpu:0")
    a=p.parse_args()
    data=dict(np.load(a.corpus,allow_pickle=False))
    old=dict(np.load(a.prior,allow_pickle=False))
    if tuple(data["features"])!=FEATURES or tuple(old["features"])!=FEATURES:
        raise ValueError("Unsupported feature schema")
    sets=[set(data[t+"_family"]) for t in ("train","validation","test")]
    if sets[0]&sets[1] or sets[0]&sets[2] or sets[1]&sets[2]:
        raise ValueError("Family leakage across partitions")
    torch.set_num_threads(2)
    a.out.mkdir(parents=True,exist_ok=True)
    variants=[
        ("guard-small",.00035,.38,.70,4601,24),
        ("guard-mid",.00055,.55,.55,4603,30),
        ("guard-hard",.00058,.95,.55,4605,34),
        ("guard-distill",.00034,.70,1.35,4607,36),
        ("guard-mid-replay",.00055,.55,.55,4611,30),
        ("quality",.00050,.19,.50,4617,32),
    ]
    candidates=[("incumbent",old)]
    receipts=[]
    for variant in variants:
        weight,r=fit_variant(data,old,variant,a.device)
        receipts.append(r)
        candidates.append((r["name"],weight))
        for fraction in (.25,.50,.75):
            candidates.append((f'{r["name"]}-mix-{fraction}',blend(old,weight,fraction)))
        print(r,flush=True)
    v=data["validation_x"]
    selection=[]
    def sort_key(m):
        row=m["all"]
        return (-row["first_pass"],-row["pass_within_three"],row["mean_grade_regret"],
                row["mean_checks"],row["first_legal_quality_regret"])
    for name,weight in candidates:
        summary=report(data,"validation",predict(v,weight))
        selection.append((sort_key(summary),name,weight,summary))
    selection.sort(key=lambda row:row[0])
    _,name,weights,best=selection[0]
    outfile=a.out/"refined.npz"
    np.savez_compressed(outfile,**weights)
    test=data["test_x"]
    ref=predict(test,old)
    now=predict(test,weights)
    geometry=cost_baselines(test)[...,1]
    result=dict(host=socket.gethostname(),device=a.device,torch=torch.__version__,
                gpu=torch.xpu.get_device_name(a.device) if a.device.startswith("xpu") else None,
                corpus_sha256=sha256(a.corpus.read_bytes()).hexdigest(),
                incumbent_sha256=sha256(a.prior.read_bytes()).hexdigest(),
                model_sha256=sha256(outfile.read_bytes()).hexdigest(),selected=name,
                candidates=len(candidates),variants=receipts,
                family_counts=dict(zip(("train","validation","test"),map(len,sets))),
                validations={n:s for _,n,_,s in selection},
                holdout={"incumbent":report(data,"test",ref),"challenger":report(data,"test",now),
                         "geometry":report(data,"test",geometry)})
    (a.out/"refinement.json").write_text(json.dumps(result,indent=2)+"\n")
    print("validation selected",name,best["all"],flush=True)
    print("holdout",{k:r["all"] for k,r in result["holdout"].items()},flush=True)


if __name__=="__main__":
    main()
