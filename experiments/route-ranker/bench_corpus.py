"""Train on the general routing corpus and benchmark fixed board-family holdouts."""

import argparse
from hashlib import file_digest
import json
import socket
from pathlib import Path

import numpy as np
import torch

from geometry import FEATURES, cost_baselines, predict
from train import evaluation, fit


def assess(scores, data, split, select):
    grade = data[split+"_grade"][select]
    allowed = data[split+"_allowed"][select]
    quality = data[split+"_quality"][select]
    order = np.argsort(-scores[select], axis=1, kind="stable")
    has_choice = allowed.any(axis=1)
    native_order = np.take_along_axis(allowed, order, 1)
    passing = order[np.arange(len(order)), np.argmax(native_order, axis=1)]
    selected_quality = np.take_along_axis(quality, passing[:, None], 1)[:, 0]
    best = np.where(allowed, quality, np.inf).min(axis=1)
    regret = (selected_quality[has_choice]-best[has_choice]).mean() if has_choice.any() else None
    return evaluation(scores[select], grade, allowed) | {"first_legal_quality_regret": float(regret) if regret is not None else None}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data", required=True, type=Path)
    p.add_argument("--output", required=True, type=Path)
    p.add_argument("--prior", type=Path)
    p.add_argument("--warm-start", action="store_true", help="Continue from the portable model supplied as --prior")
    p.add_argument("--device", default="xpu:0")
    p.add_argument("--width", type=int, default=96)
    p.add_argument("--epochs", type=int, default=32)
    a = p.parse_args()
    if a.device.startswith("xpu") and not torch.xpu.is_available():
        raise ValueError("Requested XPU is unavailable")
    torch.set_num_threads(2)
    a.output.mkdir(parents=True, exist_ok=True)
    with np.load(a.data, allow_pickle=False) as d:
        data = dict(d)
    if tuple(data["features"]) != FEATURES:
        raise ValueError("Unrecognized feature schema")
    splits = ("train", "validation", "test")
    families = {key:set(data[key+"_family"]) for key in splits}
    if any(families[a] & families[b] for a in splits for b in splits if a!=b):
        raise ValueError("Board family leakage")
    train, validation = (tuple(data[split+"_"+name] for name in ("x", "grade", "allowed"))
                         for split in ("train", "validation"))
    count = len(train[0])
    initial = None
    if a.warm_start:
        if not a.prior:
            raise ValueError("Warm start requires --prior")
        with np.load(a.prior,allow_pickle=False) as archive:
            initial=dict(archive)
    run = fit(train, validation, count, a.width, a.epochs, a.device, 701930, a.output, initial=initial)
    with np.load(a.output / (run["name"]+".npz"), allow_pickle=False) as weights:
        new = dict(weights)
    methods = {}
    for split in ("validation", "test"):
        x = data[split+"_x"]
        base = cost_baselines(x)
        methods[split] = {}
        scoring = {"wire":base[...,0], "geometry":base[...,1], "general":predict(x,new)}
        if a.prior:
            with np.load(a.prior, allow_pickle=False) as archive:
                scoring["prior"]=predict(x, dict(archive))
        keys = {"all": np.ones(len(x), bool)}
        for field in ("kind", "domain"):
            for name in np.unique(data[split+"_"+field]):
                keys[field+":"+name] = data[split+"_"+field]==name
        for name, scores in scoring.items():
            methods[split][name] = {k:assess(scores,data,split,v) for k,v in keys.items()}
    with a.data.open("rb") as source:
        sha = file_digest(source,"sha256").hexdigest()
    run["validation"] = run.pop("synthetic_holdout")
    report = dict(host=socket.gethostname(), torch=torch.__version__, device=a.device,warm_start=a.warm_start,
                  gpu=torch.xpu.get_device_name(a.device) if a.device.startswith("xpu") else None,
                  corpus_sha256=sha, runs=[run], assessments=methods)
    (a.output/"corpus-training.json").write_text(json.dumps(report,indent=2)+"\n")
    print(json.dumps({"host":report["host"], "run":run,
                      "test":{k:v["all"] for k,v in methods["test"].items()}}), flush=True)


if __name__ == "__main__":
    main()
