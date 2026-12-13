"""Benchmark rankers on native historical alternatives with independent checks."""

import argparse
import csv
from collections import Counter
from pathlib import Path
import re
import sys
from time import perf_counter

import numpy as np

from fixtures import fixtures
from geometry import FEATURES, cost_baselines, predict
from native_geometry import Native
from receipts import capture, digest, read, write


PROFILES = ("4GiB_1600_1866_binned", "16GiB_1066_1600_binned")


def flight_receipt(root, case, option, receipt, out):
    if option.flight and option.flight.is_file():
        report = read(option.flight)
        if report.get("native_sha256") == receipt["source_sha256"]:
            return report, str(option.flight), 0.0
    board = receipt["checked"]
    build = root / "build"
    closure = root / "artifacts/virtex7-som-routing-closure"
    ground = closure / "groundref-margin"
    release = build / "virtex7-release-margin-20261129"
    pins = ground / "module/pinmap/vivado-base-pins.csv"
    if case.name.startswith("aux"):
        dest = out / "pcie-flight.json"
        command = [sys.executable, str(release / "analyze-release-stack.py"),
                   str(closure / "compact-decoupler-locality/module/V7-SOM.kicad_pcb"), board,
                   str(ground / "tooling"), str(pins), str(out), "--tuning",
                   str(build / "virtex7-layer-cost-20261128/thin-tuned/changed-widths.json"),
                   "--realized-widths", str(release / "widths.json")]
    else:
        dest = out / "ddr-flight.json"
        command = [sys.executable, str(build / "virtex7-second-rank/check-rank-flight.py"),
                   board, str(pins), str(dest)]
    elapsed = capture(command, out / "timing.log")
    report = read(dest)
    if report["native_sha256"] != receipt["checked_sha256"]:
        raise ValueError(f"Unbound timing receipt {dest}")
    return report, str(dest), elapsed


def skew_ps(report, name):
    pair = report.get("pairs", {}).get(name, {})
    if not pair.get("continuous"):
        return None
    return max(abs(pair["min_P_minus_N_ps"]), abs(pair["max_P_minus_N_ps"]))


def ddr_profiles(report):
    model = report["sodimm_profiles"]
    return {key: {"ok": model[key]["pass_native_timing_screen"],
                  "data_ps": model[key]["data_screened_reserve_ps"],
                  "command_ps": model[key]["command_screened_reserve_ps"]} for key in PROFILES}


def dqs(route, root, receipt, scope, option):
    from cec_hf_pair_geometry import evaluate

    pair_dir = root / "build/virtex7-ddr-pair-cleanup/checks"
    known = {"original": "before-pair-loop", "socket-only": "paired-loop", "hand-final": "pair-loop"}
    saved = pair_dir / (known.get(option.name, "none") + ".json")
    report = read(saved) if saved.is_file() else {}
    if report.get("board_sha256") != receipt["source_sha256"]:
        report = evaluate(Path(receipt["checked"]), read(pair_dir/"pair-profile.json"),
                          read(pair_dir/"pair-sections.json"), step=.06, net_pattern=r"^DDR_DQS0_[PN]$")
        write(scope / "pair-loop.json", report)
    pair = next(x for x in report["layer_pairs"] if "DDR_DQS0_P" in x["nets"] and x["layer"] == "In2.Cu")
    chain = max(pair["matched_chains"], key=lambda row: sum(row["conductor_lengths_mm"]))
    route.update(loop_area_mm2=chain["projected_unsigned_area_mm2"],
                 parallel_fraction=chain["parallel_and_within_fraction"],
                 max_separation_mm=chain["maximum_center_separation_mm"])


def returns(case, receipt, scope, profile, baseline):
    from cec_toolkit.return_paths import audit_return_paths

    spec = profile | {"net_pattern": "^(?:" + "|".join(map(re.escape, case.nets)) + ")$"}
    report = audit_return_paths(Path(receipt["checked"]), spec)
    write(scope / "returns.json", report)
    if report.get("board_sha256") != receipt["checked_sha256"]:
        raise ValueError("Unexpected return-path source")
    status = Counter(x["status"] for x in report["transitions"]
                     if (x["net"], tuple(x["position_mm"])) not in baseline)
    return dict(status), sum(n for outcome, n in status.items()
                             if outcome not in {"stitched_reference", "shared_reference"})


def observe(root, case, option, receipt, out, profile, baseline):
    scope = out / case.name / option.name
    scope.mkdir(parents=True, exist_ok=True)
    path = scope / "observation.json"
    if path.exists():
        row = read(path)
        if row.get("checked_sha256") == receipt["checked_sha256"]:
            return row
    board = Path(receipt["checked"])
    start = perf_counter()
    native = Native(board, case.nets, profile["references"])
    x, near, missed, angles = native.preview()
    feature_seconds = perf_counter() - start
    lengths = {net: float(route[:, 5].sum()) for net, route in zip(native.active, native.lanes)}
    row = dict(name=option.name, source_sha256=receipt["source_sha256"], checked_sha256=receipt["checked_sha256"],
               native=str(board), source=receipt["source"], features=x.tolist(), native_length_mm=lengths,
               mean_length_mm=np.mean(list(lengths.values())), via_count=len(native.vias),
               joins_over_35deg=sum(a >= 35 for a in angles), feature_seconds=feature_seconds,
               native_errors=receipt["errors"], native_opens=receipt["opens"], drc_seconds=receipt["drc_seconds"],
               refilled=receipt["refill"], reject=[], detail_seconds=0.)
    if receipt["errors"] or receipt["opens"]:
        row["reject"].append("native DRC or opens")
    # Independent engineering screens form the replay gate. The ranker sees
    # geometric previews alone. It never receives results from this section.
    checks_start = perf_counter()
    if case.name == "ddr-dqs0":
        dqs(row, root, receipt, scope, option)
        if row["loop_area_mm2"] > 25 or row["parallel_fraction"] < .80:
            row["reject"].append("loop area or coupled fraction")
    if case.name == "rank2-escape":
        gauge = root / "build/virtex7-rank-drill-finish/audit-rank-drills.py"
        target = scope / "rank-drills.json"
        capture([sys.executable, str(gauge), str(board), str(target)], scope / "rank-drills.log")
        drill = read(target)
        if drill["native_sha256"] != receipt["checked_sha256"]:
            raise ValueError("Unbound drill receipt")
        row.update(min_inner_foil_clearance_mm=drill["clearance_min_mm"],
                   bores_below_0p20=drill["holes_under_threshold"])
        if row["bores_below_0p20"]:
            row["reject"].append("0.20 mm inner-foil bore clearance")
    if case.name.startswith("aux"):
        length_limit = 180 if case.name == "aux-rx0" else 52
        if row["mean_length_mm"] > length_limit:
            row["reject"].append("requested repair length benchmark")
        if not row["reject"]:
            row["return_transition_status"], missing = returns(case, receipt, scope, profile, baseline)
            if missing:
                row["reject"].append("unproved return at moved transition")
    if not row["reject"] or option.name == case.manual:
        report, source, seconds = flight_receipt(root, case, option, receipt, scope)
        row.update(timing_receipt=source, timing_seconds=seconds)
        if case.name.startswith("aux"):
            name = "AUX_RX0" if case.name == "aux-rx0" else "AUX_TX3_SRC"
            # TX3 timing is reported end-to-end across the series capacitors.
            if name not in report["pairs"] and name.endswith("_SRC"):
                name = name.removesuffix("_SRC")
            row["worst_skew_ps"] = skew_ps(report, name)
            if row["worst_skew_ps"] is None or row["worst_skew_ps"] > 5:
                row["reject"].append("package-inclusive pair timing")
        else:
            row["ddr_profiles"] = ddr_profiles(report)
            if not all(i["ok"] for i in row["ddr_profiles"].values()):
                row["reject"].append("DDR timing profiles")
            if case.name == "ddr-dqs0":
                row["worst_skew_ps"] = skew_ps(report, "DDR_DQS0")
    row["detail_seconds"] = perf_counter() - checks_start
    row["accepted"] = not row["reject"]
    write(path, row)
    print(case.name, option.name, "PASS" if row["accepted"] else ", ".join(row["reject"]), flush=True)
    return row


def evaluation_case(rows, model_weights):
    features = np.asarray([row["features"] for row in rows], np.float32)
    wire, geometry = cost_baselines(features).T
    scores = {"wire": wire, "geometry": geometry}
    scores.update({name: predict(features, weights) for name, weights in model_weights.items()})
    out = {}
    for method, score in scores.items():
        order = np.argsort(-score, kind="stable")
        winner = next((i for i, idx in enumerate(order, start=1) if rows[idx]["accepted"]), None)
        evaluated = order[:winner] if winner else order
        out[method] = dict(order=[rows[idx]["name"] for idx in order], scores=score.tolist(),
                           winner=rows[order[winner-1]]["name"] if winner else None,
                           native_checks=int(len(evaluated)), first_pass=winner == 1,
                           sequential_drc_seconds=sum(rows[idx]["drc_seconds"] for idx in evaluated),
                           first_pick=rows[order[0]]["name"])
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", required=True, type=Path)
    p.add_argument("--native", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--weight", action="append", default=[], metavar="NAME=PATH")
    a = p.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    mapping = read(a.native / "index.json")
    profile = read(a.root / "build/virtex7-release-margin-20261129/routing-audit/return-profile-2p0.json")
    weights = {}
    timings = {}
    for spec in a.weight:
        name, path = spec.split("=", 1)
        with np.load(path, allow_pickle=False) as data:
            weights[name] = dict(data)
        timings[name] = digest(Path(path))
    cases = []
    for case in fixtures(a.root):
        tickets = {opt.name: read(Path(mapping[case.name][opt.name])) for opt in case.variants}
        baseline = Native(Path(tickets[case.baseline]["checked"]), case.nets, profile["references"])
        old_vias = {(v["net"], tuple(round(x, 6) for x in v["center"])) for v in baseline.vias}
        rows = [observe(a.root, case, option, tickets[option.name], a.out, profile, old_vias)
                for option in case.variants]
        methods = evaluation_case(rows, weights)
        cases.append(dict(case=case.name, nets=case.nets, baseline=case.baseline, manual=case.manual,
                          options=rows, methods=methods))
    write(a.out / "results.json", dict(cases=cases, models_sha256=timings, features=FEATURES))
    with (a.out / "ranking-effort.csv").open("w", newline="") as stream:
        cols = ("case", "method", "first_pick", "first_pass", "winner", "native_checks", "sequential_drc_seconds")
        writer = csv.DictWriter(stream, fieldnames=cols)
        writer.writeheader()
        for case in cases:
            for method, report in case["methods"].items():
                writer.writerow({"case": case["case"], "method": method, **{key: report[key] for key in cols[2:]}})


if __name__ == "__main__":
    main()
