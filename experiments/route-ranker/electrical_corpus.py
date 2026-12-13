"""Build a family-split circuit-backed routing benchmark."""

from argparse import ArgumentParser
from collections import Counter, defaultdict
from hashlib import sha256
import json
import math
from pathlib import Path

import numpy as np

from electrical import evaluate
from electrical_features import FEATURES, encode
from geometry import perceptual_features


def bounds(**limits):
    return {k: {"value": v, "sense": "min" if k == "return_loss_db" else "max"} for k, v in limits.items()}


def geometry(role, span, length, pitch, vias, split, detour):
    displacement = math.sqrt(max(((length-.5*span)/2)**2 - (.25*span)**2, 0.))
    points = np.array([[0., 0.], [.25*span, displacement], [.75*span, displacement], [span, 0.]])
    lanes = []
    for index in range(2 if role == "pair" else 1):
        lane = points.copy()
        lane[:, 1] += index*pitch
        if index and split:
            lane[1:3, 1] += min(.7, split*.12)
        lengths = np.linalg.norm(np.diff(lane, axis=0), axis=1)
        layers = np.array([0, 1, 1], dtype=float) if vias else np.zeros(3)
        lanes.append(np.column_stack((lane[:-1], lane[1:], layers, lengths)))
    via_sites = [(span*(index + 1)/(vias + 1), 0.) for index in range(vias)]
    return perceptual_features(lanes, via_sites, [20.*detour]*2, margin=[.12])


def section(profile, width, in_pair, spacing, length, guard=False):
    # Two single-ended traces or two differential pairs, with a specified
    # separation between the victim and the adjacent aggressor.
    victim = [(0., width)]
    if profile["kind"] == "pair":
        victim.append((width+in_pair, 2*width+in_pair))
    outer = victim[-1][1]
    offset = outer + spacing
    strips = [*victim, *((a+offset, b+offset) for a, b in victim)]
    margin = (spacing - .11)/2
    guards = [(outer+margin, outer+margin+.11)] if guard else []
    return dict(stack=profile["stack"], strips_mm=strips, guards_mm=guards, length_mm=length)


SIGNAL_OPTIONS = (
    # name, width multiplier, gap multiplier, aggressor scale, co-run, transitions,
    # stub mm, signed route skew multiplier, uncoupled fraction, reference break, guard
    ("coupled", 1., 1., 2.2, .42, 0, 0., 0., 0., 0., False),
    ("short-crowded", 1., 1., .58, 1., 0, 0., .32, 0., 0., False),
    ("wider-channel", 1., 1., 3.2, .24, 0, 0., .17, 0., 0., False),
    ("pair-split", 1., 1., 1.7, .56, 0, 0., .06, .18, 0., False),
    ("extra-transitions", 1., 1., 2.2, .35, 3, .87, .23, 0., 0., False),
    ("one-transition", 1., 1., 2., .40, 1, .20, -.38, 0., 0., False),
    ("bad-skew", 1., 1., 2.3, .36, 0, 0., 1.24, 0., 0., False),
    ("skinny", .75, 1., 2.1, .44, 0, 0., -.43, 0., 0., False),
    ("wide-traces", 1.31, 1., 1.8, .50, 0, 0., .05, 0., 0., False),
    ("guarded", 1., 1., 2.1, .66, 0, 0., -.16, 0., 0., True),
    ("reference-gap", 1., 1., 2.8, .36, 0, 0., .07, 0., .62, False),
    ("opposite-skew", 1., 1., 1.9, .49, 0, 0., -.70, 0., 0., False),
)


def signal_options(profile, rng):
    kind = profile["kind"]
    h = profile["stack"]["below"][0][0]
    freq = profile["band_ghz"]*1e9
    span = profile["span_mm"] * rng.uniform(.74, 1.22)
    budget = profile.get("skew_limit_ps", 8.)
    mid = rng.uniform(-.53, .53)*budget if kind == "pair" else 0.
    package = (mid - .135*budget, mid + .135*budget)
    xtalk = profile.get("max_xtalk_db", -29.)
    z = profile["target_ohm"]
    limits = bounds(return_loss_db=13., impedance_error_pct=19., crosstalk_db=xtalk, return_gap_mm=0.)
    if kind == "pair":
        limits |= bounds(skew_ps=budget, mode_conversion_db=-20., unpaired_mm=.9)
    for row in SIGNAL_OPTIONS:
        name, wr, gr, spaced, share, via_count, stub, skew, split, reference_gap, guard = row
        # Controlled alternatives use the same start and finish for the case.
        width = round(profile["width_mm"]*wr, 4)
        pi = round(profile.get("pair_gap_mm", .18)*gr, 4)
        spacing = round(max(.34 if guard else .04, spaced*profile.get("aggressor_gap_mm", 2*h)), 4)
        stretch = 1.0 + (.16 if name == "wider-channel" else 0.) + rng.uniform(.0, .14)
        length = span * stretch
        different = split*length if kind == "pair" else 0.
        split_i = share*length
        lines = [section(profile, width, pi, spacing, split_i, guard)]
        if via_count:
            lines.append(dict(count=via_count, via=dict(inductance_nh=.21+stub*.15, pad_pf=.095, stub_mm=stub)))
        lines.append(section(profile, width, pi, max(1.1, spacing), length-split_i-different, guard))
        if different:
            lines.append(section(profile, width, pi*4.0, max(1.1, spacing), different, guard))
        route = dict(kind=kind, sections=lines, target_ohm=z, frequency_hz=(freq*.035, freq), co_run_mm=split_i,
                     mesh_mm=.021, sample_count=33, limits=limits, package_skew_ps=package,
                     pcb_skew_ps=skew*budget+rng.uniform(-.12,.12)*budget if kind == "pair" else 0.,
                     unpaired_mm=different, return_gap_mm=reference_gap)
        if guard:
            # The guard solution assumes continuous ground. Pitch is a separate
            # measured or declared candidate parameter rather than an EM credit.
            route["stitch_gap_mm"] = .90
        yield name, route, geometry(kind, span, length, width+pi, via_count, different, stretch-1)


def auxiliary_options(profile, rng):
    kind = profile["kind"]
    span = profile["span_mm"] * rng.uniform(.78, 1.18)
    load = profile.get("load_a", .70)*rng.uniform(.70, 1.26)
    input_cap = profile.get("load_pf", 9.)*rng.uniform(.72, 1.24)
    for index in range(12):
        length = span * (1. + (index / 10.) * rng.uniform(.26, .85))
        vias = (1, 1, 2, 3)[index % 4]
        if kind == "power":
            width = profile["width_mm"]*(.65 + .13*(index % 5))
            route = dict(kind=kind, current_a=load, copper_temp_c=45.,
                         runs_mm=[(length, width, profile["copper_mm"]), (length*.18, .85, profile["copper_mm"])],
                         via_banks=[dict(finished_hole_mm=.26, plating_mm=.022, span_mm=.90, parallel=vias)],
                         limits=bounds(drop_mv=profile.get("drop_budget_mv", 50.), dissipated_mw=95.,
                                       hottest_section_a_mm2=115.))
        elif kind == "decoupling":
            # Characterized, lumped mounting alternatives at the same cap and rail.
            cap = profile.get("cap_uf", 1.9)
            mount = .064 + length*profile.get("mount_nh_per_mm", .16) + .045*vias
            mount *= (.86, 1.15, 1.48)[index % 3]
            route = dict(kind=kind, effective_uf=cap, cap_esr_mohm=5.2, cap_esl_nh=.22,
                         mount_nh=mount, mount_mohm=1.0+.5*length, mount_length_mm=length,
                         source_nh=profile.get("source_nh", .84), source_mohm=17., step_a=load,
                         frequency_hz=(4e5, profile.get("band_mhz", 40.)*1e6),
                         limits=bounds(peak_z_mohm=profile.get("z_budget_mohm", 98.),
                                       mount_nh=profile.get("mount_budget_nh", .75), dc_drop_mv=28.))
        else:
            route = dict(kind=kind, driver_ohm=profile.get("driver_ohm", 100.),
                         load_pf=input_cap,
                         source_edge_ns=profile.get("source_edge_ns", 1.6),
                         length_mm=length, line_pf_per_mm=.13, via_count=vias, via_pf=.23,
                         flight_ps_per_mm=6.45, limits=bounds(threshold_ns=profile.get("timing_budget_ns", 5.),
                                                              edge_ns=profile.get("edge_budget_ns", 6.5)))
        yield f"{kind}-{index:02d}", route, geometry(kind, span, length, 0., vias, 0., length/span-1)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("profiles", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    splits, examples = defaultdict(list), defaultdict(list)
    profiles = json.loads(args.profiles.read_text())
    used_families = {}
    for profile in profiles:
        family, split, name = profile["family"], profile["split"], profile["id"]
        if split not in ("train", "validation", "test") or used_families.setdefault(family, split) != split:
            raise ValueError(f"Family leakage in {family}")
        seed = int.from_bytes(sha256(name.encode()).digest()[:8], "little")
        rng = np.random.default_rng(seed)
        labels = Counter()
        for index in range(profile.get("cases", 18)):
            build = signal_options if profile["kind"] in ("pair", "rf") else auxiliary_options
            candidates = []
            for label, route, geo in build(profile, rng):
                measured = evaluate(route)
                ok, cost = measured["passes"], measured["cost"]
                candidates.append(dict(label=label, x=encode(geo, route), allowed=ok, quality=cost,
                                       grade=(2.5 if ok else -2.5)-math.log1p(cost)))
                labels.update(measured["failed"])
                if index == 0:
                    examples[name].append(dict(label=label, route=route, result=measured))
            rng.shuffle(candidates)
            splits[split].append((f"{name}/{index:03d}", family, profile["kind"], candidates))
        print(name, profile["kind"], f"{profile.get('cases',18)} cases", dict(labels), flush=True)
    data = {"features": np.array(FEATURES)}
    statistics = {}
    for split, entries in splits.items():
        for i, field in enumerate(("case", "family", "domain")):
            data[f"{split}_{field}"] = np.asarray([entry[i] for entry in entries])
        data[f"{split}_kind"] = data[f"{split}_domain"].copy()
        for key in ("x", "allowed", "grade", "quality"):
            data[f"{split}_{key}"] = np.asarray([[p[key] for p in row[3]] for row in entries],
                                               dtype=bool if key == "allowed" else np.float32)
        statistics[split] = dict(cases=len(entries), families=len(set(data[split+"_family"])),
                                 by_role=dict(Counter(data[split+"_kind"])),
                                 with_legal_choice=int(data[split+"_allowed"].any(axis=1).sum()))
    args.out.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(args.out / "electrical-windows.npz", **data)
    (args.out / "manifest.json").write_text(json.dumps(dict(
        schema="cec.electrical-route-windows.v1", profiles=profiles, stats=statistics,
        corpus_sha256=sha256((args.out/"electrical-windows.npz").read_bytes()).hexdigest(),
    ), indent=2)+"\n")
    (args.out / "examples.json").write_text(json.dumps(examples, indent=2)+"\n")
    print(statistics, flush=True)


if __name__ == "__main__":
    main()
