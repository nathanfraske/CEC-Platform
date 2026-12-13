"""Continue training with new, separately attributed board families."""
from argparse import ArgumentParser
from hashlib import sha256
import json
from pathlib import Path
import socket

import numpy as np
import torch

from geometry import FEATURES, predict
from refine_ranker import blend, fit_variant, report


SPLITS = ("train", "validation", "test")


def read(path):
    with np.load(path, allow_pickle=False) as values:
        if tuple(values["features"]) != FEATURES:
            raise ValueError(f"Unexpected feature schema in {path}")
        return dict(values)


def join(base, added):
    result = {"features": base["features"]}
    for key, value in base.items():
        if key != "features":
            result[key] = np.concatenate((value, added[key]))
    all_cases = np.concatenate([result[f"{split}_case"] for split in SPLITS])
    if len(set(all_cases)) != len(all_cases):
        raise ValueError("Duplicate routing case across inputs")
    for index, left in enumerate(SPLITS):
        for right in SPLITS[index + 1:]:
            if set(result[f"{left}_family"]) & set(result[f"{right}_family"]):
                raise ValueError(f"Board family leakage between {left} and {right}")
    return result


def repeat_training_references(combined, added, repeats):
    result = combined.copy()
    # Every added case appears once in the combined corpus. This adjusts its
    # training weight without changing the held-out count or split.
    for key in (k for k in combined if k.startswith("train_")):
        result[key] = np.concatenate([combined[key], *([added[key]] * repeats)])
    return result


def validation_key(overall, reference):
    old, new = overall["all"], reference["all"]
    return (
        -(.72 * old["first_pass"] + .28 * new["first_pass"]),
        -(.70 * old["pass_within_three"] + .30 * new["pass_within_three"]),
        .70 * old["mean_grade_regret"] + .30 * new["mean_grade_regret"],
        .70 * old["first_legal_quality_regret"] + .30 * new["first_legal_quality_regret"],
    )


def main():
    parser = ArgumentParser(description=__doc__)
    for name in ("base", "new_references", "incumbent", "prior_challenger", "out"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--device", default="xpu:0")
    args = parser.parse_args()
    base, references = read(args.base), read(args.new_references)
    combined = join(base, references)
    incumbent, previous = read(args.incumbent), read(args.prior_challenger)
    torch.set_num_threads(3)
    args.out.mkdir(parents=True, exist_ok=True)

    variants = [
        # name, learning rate, illegal-first penalty, distillation, seed, epochs
        ("mixed-short", .00035, .48, .8, 841, 40),
        ("mixed-long", .00047, .60, .65, 843, 72),
        ("more-escapes", .00036, .73, .60, 845, 72),
        ("more-escapes-replay", .00036, .73, .60, 847, 72),
        ("grade-first", .00050, .23, .53, 849, 64),
        ("incumbent-start", .00055, .70, .55, 851, 64),
    ]
    extra_replays = (0, 1, 3, 3, 1, 2)
    choices = {"incumbent": incumbent, "previous-challenger": previous}
    runs = []
    for variant, repeats in zip(variants, extra_replays, strict=True):
        dataset = repeat_training_references(combined, references, repeats)
        initial = incumbent if variant[0] == "incumbent-start" else previous
        weights, run = fit_variant(dataset, initial, variant, args.device)
        name = run["name"]
        runs.append(run | {"extra_reference_replays": repeats})
        choices[name] = weights
        for fraction in (.35, .70):
            choices[f"{name}-blend-{fraction}"] = blend(previous, weights, fraction)
        print(run, flush=True)

    validation, ordering = {}, []
    for name, weights in choices.items():
        left = report(base, "validation", predict(base["validation_x"], weights))
        right = report(references, "validation", predict(references["validation_x"], weights))
        key = validation_key(left, right)
        validation[name] = dict(previous=left, references=right, objective=key)
        ordering.append((key, name))
    _, selected = min(ordering)
    selected_weights = choices[selected]
    output = args.out / "expanded.npz"
    np.savez_compressed(output, **selected_weights)
    named_weights = {"incumbent": incumbent, "prior_challenger": previous, "selected": selected_weights}
    holdout = {}
    for label, data in (("previous", base), ("new_references", references)):
        holdout[label] = {n: report(data, "test", predict(data["test_x"], w)) for n, w in named_weights.items()}
    inputs = (args.base, args.new_references, args.incumbent, args.prior_challenger, output)
    result = dict(
        host=socket.gethostname(), device=args.device, torch=torch.__version__,
        gpu=torch.xpu.get_device_name(args.device) if args.device.startswith("xpu") else None,
        files_sha256={file.name: sha256(file.read_bytes()).hexdigest() for file in inputs},
        new_cases={s: len(references[s + "_case"]) for s in SPLITS},
        combined_cases={s: len(combined[s + "_case"]) for s in SPLITS},
        combined_families={s: len(set(combined[s + "_family"])) for s in SPLITS},
        selected=selected, runs=runs, validation=validation, holdout=holdout,
    )
    (args.out / "expansion.json").write_text(json.dumps(result, indent=2) + "\n")
    print("Validation selection", selected, flush=True)
    for label, values in holdout.items():
        print(label, {n: r["all"] for n, r in values.items()}, flush=True)


if __name__ == "__main__":
    main()
