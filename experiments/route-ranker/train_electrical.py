"""Train a conditional proposal ranker using the mixed electrical corpus."""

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
from electrical_features import FEATURES, GEOMETRY, ROLES, infer
from geometry import cost_baselines, predict as geometry_predict


def fit(data, device, seed, epochs, width):
    torch.manual_seed(seed)
    inputs = data["train_x"]
    mean = inputs.mean(axis=(0, 1))
    scale = np.maximum(inputs.std(axis=(0, 1)), 1e-6)
    rows = torch.as_tensor(np.clip((inputs - mean)/scale, -8., 8.), device=device)
    target = torch.as_tensor(data["train_grade"], device=device)
    legal = torch.as_tensor(data["train_allowed"], device=device)
    _, owners, counts = np.unique(data["train_kind"], return_inverse=True, return_counts=True)
    case_weights = torch.tensor(len(owners)/(len(counts)*counts[owners]), dtype=torch.float32, device=device)
    model = nn.Sequential(nn.Linear(len(FEATURES), width), nn.ReLU(),
                          nn.Linear(width, width), nn.ReLU(), nn.Linear(width, 1)).to(device)
    optimizer = torch.optim.AdamW(model.parameters(), lr=.0015, weight_decay=.007)
    timer = perf_counter()
    for _ in range(epochs):
        for sample in torch.randperm(len(rows), device=device).split(56):
            scores = model(rows[sample]).squeeze(-1)
            allowed = legal[sample]
            distribution = target[sample].softmax(dim=-1)
            ranking = -(distribution*scores.log_softmax(dim=-1)).sum(dim=-1)
            legal_peak = scores.masked_fill(~allowed, -50.).amax(dim=-1)
            invalid_peak = scores.masked_fill(allowed, -50.).amax(dim=-1)
            separation = nn.functional.softplus(.45 + invalid_peak - legal_peak) * allowed.any(dim=-1)
            loss = ((ranking + .45*separation)*case_weights[sample]).mean()
            optimizer.zero_grad(set_to_none=True)
            loss.backward()
            optimizer.step()
    if device.startswith("xpu"):
        torch.xpu.synchronize(device)
    weight = dict(features=np.asarray(FEATURES), mean=mean, scale=scale)
    for i, layer in enumerate(layer for layer in model if isinstance(layer, nn.Linear)):
        weight[f"weight{i}"] = layer.weight.detach().cpu().numpy()
        weight[f"bias{i}"] = layer.bias.detach().cpu().numpy()
    return weight, perf_counter()-timer


def benchmark(values, data, split):
    ownership = data[f"{split}_kind"]
    observed = {"all": np.ones(len(ownership), dtype=bool)}
    observed.update({role: ownership == role for role in ROLES if role in ownership})
    result = {label: assess(values, data, split, mask) for label, mask in observed.items()}
    allowed = data[f"{split}_allowed"]
    ordered = np.take_along_axis(allowed, np.argsort(-values, axis=1), axis=1)
    for label, mask in observed.items():
        could_pass = mask & allowed.any(axis=1)
        result[label]["shortlist_3_feasible_cases"] = int((could_pass & ordered[:, :3].any(axis=1)).sum())
        result[label]["feasible_cases"] = int(could_pass.sum())
    return result


def main():
    p = ArgumentParser(description=__doc__)
    p.add_argument("dataset", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--device", default="xpu:0")
    p.add_argument("--legacy", action="append", default=[], metavar="LABEL=MODEL")
    args = p.parse_args()
    with np.load(args.dataset, allow_pickle=False) as archive:
        data = dict(archive)
    if tuple(data["features"]) != FEATURES:
        raise ValueError("Corpus features differ from training code")
    family = [set(data[split+"_family"]) for split in ("train", "validation", "test")]
    if family[0]&family[1] or family[0]&family[2] or family[1]&family[2]:
        raise ValueError("Board or fixture families span multiple partitions")
    torch.set_num_threads(3)
    args.out.mkdir(exist_ok=True, parents=True)
    candidates = []
    for seed, epochs, width in ((872,100,80), (983,170,96), (1193,220,112), (304,280,128)):
        weights, seconds = fit(data, args.device, seed, epochs, width)
        summary = benchmark(infer(data["validation_x"], weights), data, "validation")
        by_role = [summary[role] for role in ROLES]
        key = (-np.mean([s["first_pass"] for s in by_role]),
               -np.mean([s["pass_within_three"] for s in by_role]),
               np.mean([s["mean_grade_regret"] for s in by_role]))
        record = dict(seed=seed, epochs=epochs, width=width, seconds=seconds,
                      validation=summary, selection_key=key)
        candidates.append((key, weights, record))
        print(seed, epochs, width, seconds, key, flush=True)
    _, winner, configuration = min(candidates, key=lambda row: row[0])
    model_file = args.out / "electrical.npz"
    np.savez_compressed(model_file, **winner)
    test = data["test_x"]
    old_features = test[..., :len(GEOMETRY)]
    wire, geometric = np.moveaxis(cost_baselines(old_features), -1, 0)
    models = {"wire": wire, "geometry": geometric, "electrical_ranker": infer(test, winner),
              "full_electrical_screen": data["test_grade"]}
    legacy_hashes = {}
    for item in args.legacy:
        name, path = item.split("=", 1)
        if name in models:
            raise ValueError(f"Repeated comparison name {name}")
        legacy_hashes[name] = sha256(Path(path).read_bytes()).hexdigest()
        with np.load(path, allow_pickle=False) as archive:
            models[name] = geometry_predict(old_features, dict(archive))
    results = {name: benchmark(values, data, "test") for name, values in models.items()}
    record = dict(host=socket.gethostname(), device=args.device, torch=torch.__version__,
                  gpu=torch.xpu.get_device_name(args.device) if args.device.startswith("xpu") else None,
                  dataset_sha256=sha256(args.dataset.read_bytes()).hexdigest(),
                  weights_sha256=sha256(model_file.read_bytes()).hexdigest(), legacy=legacy_hashes,
                  runs=[item[2] for item in candidates], chosen=configuration,
                  holdout=results)
    (args.out / "electrical-training.json").write_text(json.dumps(record, indent=2)+"\n")
    print(json.dumps({name: rows["all"] for name, rows in results.items()}), flush=True)


if __name__ == "__main__":
    main()
