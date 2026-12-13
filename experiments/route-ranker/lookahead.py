"""Batched search over mutually constrained native routing alternatives.

Each slot is one editable route window or a jointly routed group. Its choices
share a fixed boundary. The caller measures copper conflicts and provides
linear timing changes. Search ranks complete compatible assignments. The
returned choices still need independent validation on the materialized board.
"""

import argparse
import hashlib
import json
from pathlib import Path
import socket
from time import perf_counter

import numpy as np
import torch


def prepare(path, device):
    with np.load(path) as data:
        arrays = {key: data[key] for key in data.files}
    boundaries = arrays["boundaries"].astype(int)
    count = int(boundaries[-1])
    if boundaries[0] != 0 or np.any(np.diff(boundaries) <= 0):
        raise ValueError("Each route slot needs a nonempty range of choices")
    if arrays["block"].shape != (count, count) or arrays["cost"].shape != (count,):
        raise ValueError("Choice costs and conflicts do not match the slot boundaries")
    if not np.array_equal(arrays["block"], arrays["block"].T):
        raise ValueError("Copper conflict table must be symmetric")
    if not np.isfinite(arrays["cost"]).all() or not np.isfinite(arrays["delay"]).all():
        raise ValueError("Choice scores and timing increments must be finite")
    limits = [arrays[key] for key in ("initial", "low", "high")]
    if any(v.shape != arrays["delay"].shape[1:] for v in limits):
        raise ValueError("Timing vectors disagree with the choice table")
    stops = boundaries.tolist()
    ranges = list(zip(stops[:-1], stops[1:]))
    low = np.zeros((len(ranges) + 1, len(limits[0])), dtype=np.float32)
    high = np.zeros_like(low)
    for i in range(len(ranges) - 1, -1, -1):
        a, b = ranges[i]
        low[i] = low[i + 1] + arrays["delay"][a:b].min(axis=0)
        high[i] = high[i + 1] + arrays["delay"][a:b].max(axis=0)
    def tensor(value, dtype):
        return torch.as_tensor(value, dtype=dtype, device=device)
    return dict(ranges=ranges, cost=tensor(arrays["cost"], torch.float32),
                block=tensor(arrays["block"], torch.bool), delay=tensor(arrays["delay"], torch.float32),
                initial=tensor(limits[0], torch.float32), low=tensor(limits[1], torch.float32),
                high=tensor(limits[2], torch.float32), min_remaining=tensor(low, torch.float32),
                max_remaining=tensor(high, torch.float32))


def search(problem, width, horizon, *, chunk=32768, finalists=12):
    if width < 1 or horizon < 0 or chunk < 1 or finalists < 1:
        raise ValueError("Expected positive beam, chunk and finalist counts and a nonnegative horizon")
    options = problem["ranges"]
    cost, block, delay = (problem[key] for key in ("cost", "block", "delay"))
    device = cost.device
    states = torch.zeros((1, 0), dtype=torch.long, device=device)
    accumulated = torch.zeros(1, device=device)
    blocked = torch.zeros((1, len(cost)), dtype=torch.bool, device=device)
    timing = problem["initial"].reshape(1, -1)
    rounds = []
    start = perf_counter()
    for depth, (first, last) in enumerate(options):
        parents = len(states)
        # Stage-by-stage expansion changes copper occupancy for every
        # surviving assignment. No candidate may overlap an assigned path.
        legal = (~blocked[:, first:last]).nonzero(as_tuple=False)
        survive = 0
        next_states = []
        for piece in legal.split(chunk):
            if piece.numel() == 0:
                continue
            parent = piece[:, 0]
            choice = piece[:, 1] + first
            value = accumulated[parent] + cost[choice]
            shift = timing[parent] + delay[choice]
            dead = blocked[parent] | block[choice]
            good = (shift + problem["max_remaining"][depth + 1] >= problem["low"] - 1e-6).all(dim=1)
            good &= (shift + problem["min_remaining"][depth + 1] <= problem["high"] + 1e-6).all(dim=1)
            rank = value.clone()
            for a, b in options[depth + 1:depth + 1 + horizon]:
                open_mask = ~dead[:, a:b]
                available = open_mask.sum(dim=1)
                good &= available > 0
                best = cost[a:b].expand(len(piece), -1).masked_fill(~open_mask, torch.inf).amin(dim=1)
                # Reward spare legal choices as a tie-break on the route cost.
                rank += best - .015 * torch.log1p(available.to(torch.float32))
            keep = good.nonzero(as_tuple=True)[0]
            survive += len(keep)
            if len(keep) == 0:
                continue
            limit = min(width, len(keep))
            part = keep[torch.topk(rank[keep], limit, largest=False, sorted=True).indices]
            # Retain the scalar ranks and parent links. Rebuild occupancy and
            # timing only for children that make the global beam.
            next_states.append((rank[part], parent[part], choice[part], value[part]))
        rounds.append(dict(depth=depth + 1, parent_states=parents,
                           expanded=parents * (last-first), clearance_compatible=len(legal),
                           timing_and_future_compatible=survive, kept=min(width,survive)))
        if not next_states:
            states = states[:0]
            break
        ranks, parents, choices, values = (
            torch.cat(parts, dim=0) for parts in zip(*next_states)
        )
        keep = torch.topk(ranks, min(width,len(ranks)), largest=False, sorted=True).indices
        selected_parents, selected_choices = parents[keep], choices[keep]
        accumulated = values[keep]
        timing = timing[selected_parents] + delay[selected_choices]
        blocked = blocked[selected_parents] | block[selected_choices]
        states = torch.cat((states[selected_parents], selected_choices[:, None]), dim=1)

    if device.type == "xpu":
        torch.xpu.synchronize(device)
    elif device.type == "cuda":
        torch.cuda.synchronize(device)
    count = len(states) if states.shape[1] == len(options) else 0
    solutions = [dict(choices=row, cost=c, timing=t) for row,c,t in
                 zip(states[:finalists].cpu().tolist(),accumulated[:min(count,finalists)].cpu().tolist(),
                     timing[:min(count,finalists)].cpu().tolist())] if count else []
    return dict(beam_width=width, horizon=horizon, complete_states=count,
                expanded=sum(r["expanded"] for r in rounds), seconds=perf_counter()-start,
                rounds=rounds, solutions=solutions)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("problem", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--device", default="cpu")
    parser.add_argument("--run", action="append", required=True,
                        help="Run a BEAM:HORIZON schedule. Repeat to compare budgets.")
    args = parser.parse_args()
    prepared = prepare(args.problem, args.device)
    torch.set_grad_enabled(False)
    torch.set_num_threads(2)
    fingerprint = hashlib.sha256(args.problem.read_bytes()).hexdigest()
    meta = dict(host=socket.gethostname(),device=args.device,torch=torch.__version__,
                problem_sha256=fingerprint,script_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    if args.device.startswith("xpu"):
        meta["gpu"]=torch.xpu.get_device_name(torch.device(args.device))
    results = []
    for budget in args.run:
        width, horizon = map(int, budget.split(":"))
        if args.device.startswith("xpu"):
            torch.xpu.reset_peak_memory_stats(torch.device(args.device))
        r = search(prepared, width, horizon)
        results.append(r)
        if args.device.startswith("xpu"):
            r["peak_gpu_allocated_bytes"]=torch.xpu.max_memory_allocated(torch.device(args.device))
        print(budget,r["expanded"],r["complete_states"],round(r["seconds"],4),
              r["solutions"][0]["cost"] if r["solutions"] else None,flush=True)
        args.out.write_text(json.dumps(meta|{"runs":results},indent=2)+"\n")


if __name__ == "__main__":
    main()
