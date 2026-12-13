"""Audit proposal coverage, ranking, and weakest margin on a frozen electrical holdout."""

from argparse import ArgumentParser
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path

import numpy as np

from electrical import evaluate, preflight
from electrical_corpus import auxiliary_options, signal_options
from electrical_features import encode, infer


def describe(index, proposals, solved):
    result = solved[index]
    return dict(proposal=proposals[index][0], cost=result["cost"],
                binding_limit=result["binding_limit"],
                worst_limit_usage=result["worst_limit_usage"],
                metrics=result["metrics"], limits=proposals[index][1]["limits"])


def audit(profiles, data, weights, depth):
    scores = infer(data["test_x"], weights)
    results = []
    for profile in profiles:
        if profile["split"] != "test":
            continue
        role = profile["kind"]
        seed = int.from_bytes(sha256(profile["id"].encode()).digest()[:8], "little")
        rng = np.random.default_rng(seed)
        generate = signal_options if role in ("rf", "pair") else auxiliary_options
        for instance in range(profile.get("cases", 18)):
            key = f"{profile['id']}/{instance:03d}"
            index = len(results)
            proposals = list(generate(profile, rng))
            rng.shuffle(proposals)
            if key != data["test_case"][index] or not np.allclose(
                data["test_x"][index], [encode(geo, route) for _, route, geo in proposals],
            ):
                raise ValueError(f"Candidate features changed for {key}")

            cheap = [preflight(route) for _, route, _ in proposals]
            solved = [evaluate(route) for _, route, _ in proposals]
            passes = np.array([row["passes"] for row in solved])
            if not np.array_equal(passes, data["test_allowed"][index]) or not np.allclose(
                data["test_quality"][index], [row["cost"] for row in solved],
            ):
                raise ValueError(f"Electrical labels changed for {key}")
            if any(ok and not check["passes"] for ok, check in zip(passes, cheap)):
                raise ValueError(f"Preflight removed a passing proposal from {key}")

            order = np.argsort(-scores[index], kind="stable")
            filtered = [i for i in order if cheap[i]["passes"]]
            shortlist = filtered[:depth]
            eligible = sorted(np.flatnonzero(passes), key=lambda i: solved[i]["cost"])
            raw_first = order[0]
            first = filtered[0] if filtered else None
            shortlist_passes = [i for i in eligible if i in shortlist]
            selected = shortlist_passes[0] if shortlist_passes else None
            row = dict(case=key, role=role, feasible_choices=len(eligible),
                       raw_first=proposals[raw_first][0], raw_first_failures=solved[raw_first]["failed"],
                       preflight_first=proposals[first][0] if first is not None else None,
                       preflight_first_pass=first is not None and bool(passes[first]),
                       preflight_filtered=len(proposals)-len(filtered),
                       route_count=len(proposals), shortlist_count=len(shortlist),
                       shortlist_full_solves=sum(bool(cheap[i]["remaining"]) for i in shortlist),
                       full_pool_solves=sum(bool(report["remaining"]) for report in cheap),
                       shortlist_pass=selected is not None, shortlist_regret=None, margin_trade=None)
            if eligible:
                cheapest = eligible[0]
                best_headroom = min(eligible, key=lambda i: solved[i]["worst_limit_usage"])
                if selected is not None:
                    row["shortlist_regret"] = solved[selected]["cost"] - solved[cheapest]["cost"]
                gap = solved[cheapest]["worst_limit_usage"] - solved[best_headroom]["worst_limit_usage"]
                if gap > 1e-9:
                    row["margin_trade"] = dict(usage_reduction=gap, mean_score_pick=describe(cheapest, proposals, solved),
                                               weakest_margin_pick=describe(best_headroom, proposals, solved))
            results.append(row)
    if len(results) != len(scores):
        raise ValueError("The replay omitted holdout cases")
    return results


def summarize(results):
    trades = [row["margin_trade"] for row in results if row["margin_trade"]]
    regrets = [row["shortlist_regret"] for row in results if row["shortlist_regret"] is not None]
    return dict(cases=len(results), feasible_cases=sum(row["feasible_choices"] > 0 for row in results),
                raw_first_pass=sum(not row["raw_first_failures"] for row in results),
                raw_first_failures_with_alternative=dict(Counter(reason for row in results
                    if row["feasible_choices"] for reason in row["raw_first_failures"])),
                preflight_first_pass=sum(row["preflight_first_pass"] for row in results),
                preflight_filtered=sum(row["preflight_filtered"] for row in results),
                shortlist_pass=sum(row["shortlist_pass"] for row in results),
                shortlist_count=sum(row["shortlist_count"] for row in results),
                shortlist_full_solves=sum(row["shortlist_full_solves"] for row in results),
                full_pool_solves=sum(row["full_pool_solves"] for row in results),
                route_count=sum(row["route_count"] for row in results),
                shortlist_regret=float(np.mean(regrets)) if regrets else None,
                mean_vs_weakest_cases=len(trades),
                mean_vs_weakest_usage_reduction=max((row["usage_reduction"] for row in trades), default=0.))


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("profiles", type=Path)
    parser.add_argument("corpus", type=Path)
    parser.add_argument("weights", type=Path)
    parser.add_argument("report", type=Path)
    parser.add_argument("--depth", type=int, default=3)
    args = parser.parse_args()
    if args.depth < 1:
        parser.error("Shortlist depth must be positive")
    profiles = json.loads(args.profiles.read_text())
    with np.load(args.corpus, allow_pickle=False) as corpus, np.load(args.weights, allow_pickle=False) as weights:
        results = audit(profiles, dict(corpus), dict(weights), args.depth)
    by_role = {role: summarize([row for row in results if row["role"] == role])
               for role in sorted({row["role"] for row in results})}
    report = dict(depth=args.depth, inputs_sha256={name: sha256(path.read_bytes()).hexdigest()
                  for name, path in (("profiles", args.profiles), ("corpus", args.corpus), ("weights", args.weights))},
                  overall=summarize(results), by_role=by_role, cases=results)
    args.report.write_text(json.dumps(report, indent=2)+"\n")
    print(json.dumps({"overall": report["overall"], "by_role": by_role}, indent=2))


if __name__ == "__main__":
    main()
