"""Fit a listwise PCB repair candidate ranker on CPU or a requested XPU."""

import argparse
import json
import os
import socket
from pathlib import Path
from time import perf_counter

import numpy as np
import torch
from torch import nn

from geometry import FEATURES, cost_baselines
from synthetic import make_set


def evaluation(score, grade, allowed):
    order = np.argsort(-score, axis=1, kind="stable")
    passes = np.take_along_axis(allowed, order, 1)
    available = passes.any(axis=1)
    rank = np.where(available, np.argmax(passes, axis=1) + 1, score.shape[1] + 1)
    selected = np.take_along_axis(grade, order[:, :1], 1).ravel()
    return dict(cases=len(rank), first_pass=float(np.mean(rank == 1)),
                pass_within_three=float(np.mean(rank <= 3)),
                mean_checks=float(rank[available].mean()) if available.any() else None,
                median_checks=float(np.median(rank[available])) if available.any() else None,
                no_passing_candidate=int((~available).sum()),
                mean_grade_regret=float(np.mean(grade.max(axis=1) - selected)))


def encode(x, mean, scale):
    return ((x - mean) / scale).clamp(-6, 6)


def fit(train, hold, count, width, epochs, device, seed, output, initial=None):
    torch.manual_seed(seed)
    x, grade, allowed = train
    x, grade, allowed = x[:count], grade[:count], allowed[:count]
    x = torch.as_tensor(x, device=device)
    mean = x.mean(dim=(0, 1))
    scale = x.std(dim=(0, 1)).clamp_min(.045)
    if initial is not None:
        if tuple(initial["features"])!=FEATURES or len(initial["bias0"])!=width:
            raise ValueError("Initial model does not match the feature schema and width")
        mean = torch.as_tensor(initial["mean"],device=device)
        scale = torch.as_tensor(initial["scale"],device=device)
    x = encode(x, mean, scale)
    target = torch.as_tensor(grade, device=device).softmax(dim=1)
    labels = torch.as_tensor(allowed, dtype=torch.float32, device=device)
    h = encode(torch.as_tensor(hold[0], device=device), mean, scale)
    model = nn.Sequential(nn.Linear(len(FEATURES), width), nn.ReLU(),
                          nn.Linear(width, width), nn.ReLU(), nn.Linear(width, 1)).to(device)
    if initial is not None:
        with torch.no_grad():
            for i, layer in enumerate(item for item in model if isinstance(item,nn.Linear)):
                layer.weight.copy_(torch.as_tensor(initial[f"weight{i}"],device=device))
                layer.bias.copy_(torch.as_tensor(initial[f"bias{i}"],device=device))
    optimizer = torch.optim.AdamW(model.parameters(), lr=.0012 if initial is not None else .0025, weight_decay=.006)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, epochs, eta_min=.00035)
    if device.startswith("xpu"):
        torch.xpu.synchronize(device)
    start = perf_counter()
    for _ in range(epochs):
        model.train()
        for picks in torch.randperm(count, device=device).split(64):
            pred = model(x[picks]).squeeze(-1)
            list_loss = -(target[picks] * pred.log_softmax(dim=1)).sum(dim=1).mean()
            sign_loss = nn.functional.binary_cross_entropy_with_logits(pred, labels[picks])
            optimizer.zero_grad(set_to_none=True)
            (list_loss + .30 * sign_loss).backward()
            optimizer.step()
        scheduler.step()
    if device.startswith("xpu"):
        torch.xpu.synchronize(device)
    duration = perf_counter() - start
    model.eval()
    with torch.no_grad():
        test = model(h).squeeze(-1).cpu().numpy()
    name = f"{count}-cases-{width}-wide"
    if output:
        layers = [m for m in model if isinstance(m, nn.Linear)]
        weights = {f"weight{i}": m.weight.detach().cpu().numpy() for i, m in enumerate(layers)}
        biases = {f"bias{i}": m.bias.detach().cpu().numpy() for i, m in enumerate(layers)}
        np.savez_compressed(output / (name + ".npz"), mean=mean.cpu().numpy(), scale=scale.cpu().numpy(),
                            features=np.asarray(FEATURES), **weights, **biases)
    scores = evaluation(test, hold[1], hold[2])
    return dict(name=name, width=width, training_cases=count, parameters=sum(p.numel() for p in model.parameters()),
                epochs=epochs, seconds=duration, synthetic_holdout=scores)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", default="xpu:0")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--runs", default="128:64,512:64,896:96")
    parser.add_argument("--epochs", type=int, default=32)
    parser.add_argument("--train-cases", type=int, default=896)
    parser.add_argument("--blocked-fraction", type=float, default=0.0)
    parser.add_argument("--blocked-holdout", action="store_true")
    parser.add_argument("--references", type=Path)
    parser.add_argument("--reference-repeat", type=int, default=12)
    args = parser.parse_args()
    torch.set_num_threads(2)
    if args.device.startswith("xpu") and not torch.xpu.is_available():
        raise SystemExit("Requested XPU is unavailable")
    args.output.mkdir(parents=True, exist_ok=True)
    sizes = [tuple(int(v) for v in run.split(":")) for run in args.runs.split(",")]
    print(socket.gethostname(), torch.__version__, args.device, flush=True)
    start = perf_counter()
    if args.cache.exists():
        with np.load(args.cache) as data:
            train = tuple(data[k] for k in ("train_x", "train_grade", "train_pass"))
            hold = tuple(data[k] for k in ("hold_x", "hold_grade", "hold_pass"))
    else:
        train = make_set(args.train_cases, seed=88913, blocked_fraction=args.blocked_fraction)
        hold = make_set(240, seed=702110, blocked_fraction=float(args.blocked_holdout))
        np.savez_compressed(args.cache, train_x=train[0], train_grade=train[1], train_pass=train[2],
                            hold_x=hold[0], hold_grade=hold[1], hold_pass=hold[2])
    reference_count = 0
    if args.references:
        with np.load(args.references) as examples:
            real = tuple(examples[k] for k in ("train_x", "train_grade", "train_pass"))
        reference_count = len(real[0])
        total_real = reference_count * args.reference_repeat
        if total_real >= len(train[0]):
            raise ValueError("Reference repeat exceeds the fixed training budget")
        order = np.random.default_rng(32514).permutation(len(train[0]))
        train = tuple(np.concatenate((part[:len(part)-total_real], np.repeat(references, args.reference_repeat, axis=0)))[order]
                      for part, references in zip(train, real))
    preparation = perf_counter() - start
    print(f"Procedural examples available after {preparation:.2f} s", flush=True)
    base = cost_baselines(hold[0])
    hardware = {"host": socket.gethostname(), "device": args.device, "torch": torch.__version__,
                "gpu": torch.xpu.get_device_name(args.device) if args.device.startswith("xpu") else None,
                "visible_xpu": torch.xpu.device_count(), "cpu": os.cpu_count()}
    out = dict(hardware=hardware, elapsed_prepare_seconds=preparation, features=FEATURES,
               candidate_count=int(train[1].size), train_cases=len(train[0]), train_pass_fraction=float(train[2].mean()),
               validation_cases=len(hold[0]), validation_candidate_count=int(hold[1].size),
               blocked_fraction=args.blocked_fraction, blocked_holdout=args.blocked_holdout,
               reference_contexts=reference_count, reference_repeat=args.reference_repeat if args.references else 0,
               wire_synthetic=evaluation(base[..., 0], hold[1], hold[2]),
               geometric_synthetic=evaluation(base[..., 1], hold[1], hold[2]), runs=[])
    for count, width in sizes:
        if count > len(train[0]):
            raise ValueError(f"requested {count} cases, only {len(train[0])} in cache")
        result = fit(train, hold, count, width, args.epochs, args.device, 701930, args.output)
        out["runs"].append(result)
        print(json.dumps(result), flush=True)
        (args.output / "training.json").write_text(json.dumps(out, indent=2) + "\n")


if __name__ == "__main__":
    main()
