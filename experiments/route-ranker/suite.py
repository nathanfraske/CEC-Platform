"""Rank route alternatives from any native KiCad project using a JSON suite."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
import math
from pathlib import Path
import re
from time import perf_counter

import numpy as np

from geometry import FEATURES, cost_baselines, predict
from native_geometry import Native
from receipts import digest, read, receive_board, write


SCHEMA = "cec.route-suite.v1"
CHECKS = {
    "max_mean_length_mm": ("mean_length_mm", "max"),
    "max_length_spread_mm": ("length_spread_mm", "max"),
    "max_join_deg": ("max_join_deg", "max"),
    "min_parallel_fraction": ("near_parallel_fraction", "min"),
    "min_local_copper_gap_mm": ("local_copper_gap_mm", "min"),
}


def identifier(name):
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", name):
        raise ValueError(f"Invalid case or candidate ID: {name!r}")
    return name


def check_suite(path):
    suite = read(path)
    if suite.get("schema") != SCHEMA or not suite.get("cases"):
        raise ValueError(f"Expected a nonempty {SCHEMA} manifest")
    ids = set()
    for case in suite["cases"]:
        key = identifier(case["id"])
        if key in ids:
            raise ValueError(f"Repeated case {key}")
        ids.add(key)
        nets = case["nets"]
        if not nets or len(set(nets)) != len(nets) or any(not isinstance(n, str) or not n for n in nets):
            raise ValueError(f"{key} must supply unique exact native net names")
        constraints = case.get("constraints", {})
        if set(constraints)-set(CHECKS)-{"allowed_layers"}:
            raise ValueError(f"Unrecognized constraint keys in {key}")
        for limit in constraints.keys() & CHECKS.keys():
            value = constraints[limit]
            if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
                raise ValueError(f"Invalid {limit} in {key}")
        if "allowed_layers" in constraints:
            layers = constraints["allowed_layers"]
            if not isinstance(layers,list) or not layers or any(not isinstance(layer,str) for layer in layers):
                raise ValueError(f"Invalid permitted layers in {key}")
        if "min_parallel_fraction" in constraints and (len(nets)<2 or constraints["min_parallel_fraction"]>1):
            raise ValueError(f"Invalid parallel fraction for {key}")
        window = case.get("window_mm")
        if window is not None and (len(window)!=4 or not all(type(x) in (float,int) and math.isfinite(x) for x in window)
                                   or window[2]<=window[0] or window[3]<=window[1]):
            raise ValueError(f"Invalid observation window for {key}")
        options = [identifier(c["id"]) for c in case["candidates"]]
        if len(options)<2 or len(set(options))!=len(options) or not any(c.get("rank",True) for c in case["candidates"]):
            raise ValueError(f"{key} must supply distinct candidate IDs")
        if case.get("drc_baseline") and case["drc_baseline"] not in options:
            raise ValueError(f"Unknown DRC baseline in {key}")
        if "si_policy" in case:
            from si_policy import rules

            rules(case["si_policy"])
    return suite["cases"]


def resolve(base, source):
    candidate = (base / source).resolve()
    if not candidate.is_file():
        raise ValueError(f"Input file missing: {candidate}")
    return candidate


def observe(board, case, option, project, base=None):
    start = perf_counter()
    native = Native(board, tuple(case["nets"]), case.get("references"))
    absent = sorted(set(case["nets"]) - set(native.active))
    lanes, widths, active, vias = native.window(case.get("window_mm"))
    shape = native.preview(lanes, vias, widths) if lanes else None
    layers = sorted({native.layer_names[int(i)] for rows in lanes for i in np.unique(rows[:, 4])})
    info = dict(layers=layers, via_count=len(vias), missing_routed_nets=absent)
    reject = ["missing routed nets"] if absent else []
    if set(active) != set(case["nets"]) and case.get("window_mm"):
        reject.append("observation window omits target copper")
    if shape:
        features, _, _, angles = shape
        lengths = {net: float(rows[:, 5].sum()) for net, rows in zip(active, lanes)}
        values = list(lengths.values())
        info.update(length_mm=lengths, mean_length_mm=float(np.mean(values)),
                    length_spread_mm=max(values)-min(values), max_join_deg=max(angles, default=0.),
                    joins_over_35_deg=sum(angle>35 for angle in angles), near_parallel_fraction=float(features[8]),
                    median_neighbor_pitch_mm=float(features[9]), pitch_variation_mm=float(features[10]),
                    via_row_scatter_mm=float(features[11]))
    limits = case.get("constraints", {})
    if "min_local_copper_gap_mm" in limits and lanes:
        from windows import BoardWindows, copper_gap

        search = max(1.5, limits["min_local_copper_gap_mm"] + .02)
        info["local_copper_gap_mm"] = copper_gap(BoardWindows(board), set(case["nets"]), case.get("window_mm"), search)
    for name, limit in limits.items():
        if name == "allowed_layers":
            if set(layers)-set(limit):
                reject.append(name)
            continue
        key, mode = CHECKS[name]
        value = info.get(key)
        if value is None or mode == "max" and value > limit or mode == "min" and value < limit:
            reject.append(name)
    terminal_map = {n: sorted([list(place[:2]) for place in native.ports[n]]) for n in case["nets"]}
    si = None
    if case.get("si_policy"):
        from si_policy import geometry_screen

        si = geometry_screen(native.board, case["nets"], case["si_policy"], case.get("window_mm"))
        if not si["passes"]:
            reject.append("SI geometry policy")
    board_sha = digest(board)
    feedback, physical_features = None, None
    model = option.get("electrical_model")
    if model is not None:
        from electrical import evaluate, preflight

        model_file = resolve(base or board.parent, model)
        detail = read(model_file)
        if (detail["board_sha256"] != board_sha or set(detail["nets"]) != set(case["nets"])):
            raise ValueError(f"Electrical model in {model_file} belongs to different copper or nets")
        route, fence = detail["route"], None
        if detail.get("fence"):
            from cec_toolkit.return_paths import audit_fence

            fence = audit_fence(board, detail["fence"])
            route = route | {"stitch_gap_mm": fence["max_gap_mm"]}
            if not fence["passes"]:
                reject.append("grounded stitch spacing")
        feedback = evaluate(route) | {"model_sha256": digest(model_file),
                                      "provenance": detail["provenance"], "fence": fence,
                                      "preflight": preflight(route)}
        if shape:
            from electrical_features import encode

            physical_features = encode(shape[0], route).tolist()
        reject.extend("electrical " + issue for issue in feedback["failed"])
    elif case.get("require_electrical") and option.get("rank", True):
        reject.append("electrical model absent")
    readability = None
    if case.get("readability") and shape and not absent and set(active) == set(case["nets"]):
        from readability import score

        readability = score(native, case.get("window_mm"), case["readability"])
    return dict(id=option["id"], board=str(board), board_sha256=board_sha, metrics=info, si=si,
                electrical=feedback, readability=readability,
                electrical_features=physical_features,
                project_files={k: str(p) for k,p in project.items()}, issues=reject,
                terminals=terminal_map, features=shape[0].tolist() if shape else None,
                seconds=perf_counter()-start)


def rank_rows(rows, models, electrical_weights=None):
    scores = {name: {} for name in ("wire", "geometry", *models)}
    electrical = {row["id"]: -row["electrical"]["cost"] for row in rows if row.get("electrical")}
    if electrical:
        scores["electrical"] = electrical
    readability = {row["id"]: row["readability"]["score"] for row in rows if row.get("readability")}
    if readability:
        scores["readability"] = readability
    if electrical_weights is not None:
        from electrical_features import infer

        preview = {row["id"]: float(infer(np.array(row["electrical_features"]), electrical_weights))
                   for row in rows if row.get("electrical_features") is not None}
        if preview:
            scores["electrical_preview"] = preview
    for row in rows:
        if row["features"] is None:
            continue
        x = np.array(row["features"], np.float32)
        wire, geometry = cost_baselines(x)
        scores["wire"][row["id"]], scores["geometry"][row["id"]] = float(wire), float(geometry)
        for name, weights in models.items():
            scores[name][row["id"]] = float(predict(x, weights))
    return {name: dict(scores=score, order=sorted(rows, key=lambda row: (bool(row["issues"]),
                 -score.get(row["id"], -math.inf), row["id"]))) for name, score in scores.items()}


def gate_report(order, native_mode):
    eligible = [row for row in order if not row["issues"]]
    first = eligible[0]["id"] if eligible else None
    if native_mode == "all":
        attempts = []
        passing = None
        for r in eligible:
            attempts.append(r["id"])
            if r["native_check"] == "pass":
                passing = r["id"]
                break
        return dict(first_pick=first, passing_candidate=passing, drc_attempts=len(attempts), attempted=attempts)
    verified = next((r["id"] for r in eligible if r.get("native_check")=="pass"), None)
    return dict(first_pick=first, observed_passing_candidate=verified)


def drc_signatures(receipt):
    result = read(Path(receipt["drc_report"]))
    def signature(row):
        witnesses = []
        for item in row.get("items", []):
            if item.get("uuid"):
                witnesses.append(item["uuid"])
            else:
                p = item.get("pos", {})
                witnesses.append(repr((item.get("description"), p.get("x"), p.get("y"))))
        return row["type"], tuple(sorted(witnesses)), row.get("description")
    return (Counter(signature(r) for r in result["violations"] if r.get("severity")=="error"),
            Counter(signature(r) for r in result["unconnected_items"] if r.get("severity")!="exclusion"))


def run_case(case, base, out, models, native_mode, workers, electrical_weights=None):
    area = out / case["id"]
    rows, project, inputs = [], {}, {}
    for option in case["candidates"]:
        key = option["id"]
        board = resolve(base, option["board"])
        inputs[key] = board
        settings = {}
        for suffix, field in ((".kicad_pro", "project"), (".kicad_dru", "rules")):
            explicit = option.get(field, case.get(field))
            default = board.with_suffix(suffix)
            if explicit is not None:
                settings[suffix] = resolve(base, explicit)
            elif default.is_file():
                settings[suffix] = default
        project[key] = settings
        rows.append(observe(board, case, option, settings, base) | {"rank": option.get("rank", True)})
    for row in rows[1:]:
        if row["terminals"] != rows[0]["terminals"]:
            row["issues"].append("terminal mapping differs from the first candidate")
    scores = rank_rows([row for row in rows if row["rank"]], models, electrical_weights)
    check = {row["id"] for row in rows} if native_mode=="all" else set()
    if native_mode=="first":
        check.update(id_ for s in scores.values() if (id_:=gate_report(s["order"], "none")["first_pick"]))
    baseline = case.get("drc_baseline")
    if check and baseline:
        check.add(baseline)
    def receive(key):
        return key, receive_board(inputs[key], area / "native" / key, project[key])
    with ThreadPoolExecutor(workers) as pool:
        receipts = dict(pool.map(receive, sorted(check)))
    # Refill can invalidate both the original board geometry and a bound model.
    # Rank observations from the checked copy, never carry over stale costs.
    for index, (row, option) in enumerate(zip(rows, case["candidates"])):
        receipt = receipts.get(row["id"])
        if not receipt:
            continue
        if receipt["source_sha256"] != row["board_sha256"]:
            raise ValueError("Native input changed during ranking")
        if receipt["checked_sha256"] != row["board_sha256"]:
            checked = Path(receipt["checked"])
            current = dict(option)
            stale = current.pop("electrical_model", None)
            settings = {suffix: checked.with_suffix(suffix) for suffix in receipt["checked_rules"]}
            fresh = observe(checked, case, current, settings, base)
            if fresh["board_sha256"] != receipt["checked_sha256"]:
                raise ValueError("Checked copper changed during observation")
            if stale is not None:
                fresh["issues"].append("electrical model requires rebinding to refilled copper")
            rows[index] = fresh | dict(rank=row["rank"], source_board_sha256=row["board_sha256"])
    for row in rows[1:]:
        reason = "terminal mapping differs from the first candidate"
        if row["terminals"] != rows[0]["terminals"] and reason not in row["issues"]:
            row["issues"].append(reason)
    scores = rank_rows([row for row in rows if row["rank"]], models, electrical_weights)
    before = drc_signatures(receipts[baseline]) if baseline in receipts else None
    for row in rows:
        if row["id"] in receipts:
            d = receipts[row["id"]]
            if before:
                after = drc_signatures(d)
                errors, opens = (sum((new-old).values()) for old,new in zip(before,after))
                row.update(new_drc_errors=errors, new_native_opens=opens)
                passes = errors==0 and opens==0 and d["opens"]<=receipts[baseline]["opens"]
            else:
                passes = d["errors"]==0 and d["opens"]==0
            row.update(native_check="pass" if passes else "fail", native_receipt=d)
        else:
            row["native_check"] = "unverified"
    methods = {name: {"order": [row["id"] for row in method["order"]], "score": method["scores"],
                      **gate_report(method["order"], native_mode)} for name, method in scores.items()}
    return dict(id=case["id"], family=case.get("family"), kind=case.get("kind"), nets=case["nets"],
                constraints=case.get("constraints", {}), window_mm=case.get("window_mm"),
                drc_baseline=baseline, si_policy=case.get("si_policy"), methods=methods, candidates=rows)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("suite", type=Path)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--weight", action="append", default=[], metavar="NAME=FILE")
    p.add_argument("--electrical-weight", type=Path, help="Optional physics-trained proposal ranker")
    p.add_argument("--native", choices=("none", "first", "all"), default="none")
    p.add_argument("--workers", type=int, default=3)
    a = p.parse_args()
    opts = check_suite(a.suite)
    models, hashes = {}, {}
    for spec in a.weight:
        name, location = spec.split("=", 1)
        if name in ("wire", "geometry", "electrical", "electrical_preview", "readability", *models):
            raise ValueError(f"Duplicate method {name}")
        with np.load(location, allow_pickle=False) as archive:
            models[name] = dict(archive)
        hashes[name] = digest(Path(location))
    electrical_weights = None
    if a.electrical_weight:
        with np.load(a.electrical_weight, allow_pickle=False) as archive:
            electrical_weights = dict(archive)
        hashes["electrical_preview"] = digest(a.electrical_weight)
    a.out.mkdir(parents=True, exist_ok=True)
    cases = [run_case(case, a.suite.parent, a.out, models, a.native, a.workers, electrical_weights)
             for case in opts]
    write(a.out / "suite-results.json", dict(schema=SCHEMA, scope="candidate ranking and optional whole-board DRC",
                                              input_sha256=digest(a.suite), feature_names=FEATURES,
                                              models_sha256=hashes, native_mode=a.native, cases=cases))


if __name__ == "__main__":
    main()
