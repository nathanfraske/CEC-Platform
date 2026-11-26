"""Measure pin-to-pin and die-to-pin skew of differential buses using native flight reports.

Flight reports contain independently traced P and N conductors, true copper/via traversal
in ps and optional package minimum/maximum delay. The group file specifies the lanes that
transfer data in the same direction. A reference clock is a separate pair.
"""

import argparse
import csv
from itertools import permutations
import json
from pathlib import Path


def read_lanes(reports):
    """Give each differential lane a board-only and an independent package-center interval."""
    hashes = {report["native_sha256"] for report in reports}
    if len(hashes) != 1:
        raise ValueError("Flight reports must describe the same native board")
    lanes = {}
    for report in reports:
        for name, pair in report["pairs"].items():
            legs = [report["legs"][name + "_" + polarity] for polarity in "PN"]
            if name in lanes:
                raise ValueError(f"Duplicate pair {name} across inputs")
            paths_ok = all(
                leg.get("native_continuity")
                and leg.get("graph_continuity")
                and leg.get("native_multilayer_cycles") == 0
                for leg in legs
            )
            board = [leg.get("board_ps") for leg in legs]
            package = [[leg.get("package_min_ps"), leg.get("package_max_ps")] for leg in legs]
            if any(v is None for v in board):
                paths_ok = False
            has_package = all(v is not None for interval in package for v in interval)
            if has_package and any(a > b for a, b in package):
                raise ValueError(f"Reversed package interval on {name}")
            row = {
                "lane": name,
                "continuous_and_acyclic": paths_ok,
                "P_ball": legs[0]["ball"],
                "N_ball": legs[1]["ball"],
                "P_pin": legs[0]["connector"],
                "N_pin": legs[1]["connector"],
                "P_board_ps": board[0],
                "N_board_ps": board[1],
                "P_package_min_ps": package[0][0],
                "P_package_max_ps": package[0][1],
                "N_package_min_ps": package[1][0],
                "N_package_max_ps": package[1][1],
                "board_center_ps": None,
                "center_min_ps": None,
                "center_nominal_ps": None,
                "center_max_ps": None,
                "PN_board_ps": None,
                "PN_min_ps": None,
                "PN_max_ps": None,
            }
            for polarity, leg in zip("PN", legs):
                for key in ("outer_mm", "inner_mm", "vertical_mm", "maximum_unused_barrel_stub_mm"):
                    row[f"{polarity}_{key}"] = leg.get(key)
            if paths_ok:
                row["board_center_ps"] = sum(board) / 2
                row["PN_board_ps"] = board[0] - board[1]
                if has_package:
                    min_a, max_a = [board[0] + v for v in package[0]]
                    min_b, max_b = [board[1] + v for v in package[1]]
                    row.update(
                        center_min_ps=(min_a + min_b) / 2,
                        center_max_ps=(max_a + max_b) / 2,
                        center_nominal_ps=(min_a + min_b + max_a + max_b) / 4,
                        PN_min_ps=min_a - max_b,
                        PN_max_ps=max_a - min_b,
                    )
            lanes[name] = row
    return hashes.pop(), lanes


def add_contact_delays(lanes, model):
    """Add differential-center flight through a mate without inferring P/N imbalance."""
    for name, lane in lanes.items():
        bounds = model.get("per_lane", {}).get(name, model.get("default"))
        if bounds is None:
            continue
        low, nominal, high = (bounds[key] for key in ("min_ps", "nominal_ps", "max_ps"))
        if not (0 <= low <= nominal <= high):
            raise ValueError(f"Invalid contact delay on {name}")
        for key, delay in (("min", low), ("nominal", nominal), ("max", high)):
            value = lane["center_" + key + "_ps"]
            lane["carrier_center_" + key + "_ps"] = None if value is None else value + delay


def measure_groups(lanes, specification):
    output = []
    for group in specification["groups"]:
        names = group["lanes"]
        if len(names) < 2 or len(set(names)) != len(names):
            raise ValueError(f"Group {group['name']} must contain at least two distinct lanes")
        selected = [lanes[name] for name in names]
        row = dict(group)
        row.update(
            board_spread_ps=None,
            nominal_spread_ps=None,
            independent_spread_ps=None,
            interval_latest_lane=None,
            interval_earliest_lane=None,
        )
        if all(l["board_center_ps"] is not None for l in selected):
            times = [l["board_center_ps"] for l in selected]
            row["board_spread_ps"] = max(times) - min(times)
        if all(l["center_min_ps"] is not None for l in selected):
            times = [l["center_nominal_ps"] for l in selected]
            row["nominal_spread_ps"] = max(times) - min(times)
            # Comparing the two corners of one lane to itself cannot create inter-lane skew.
            dt, late, early = max(
                (a["center_max_ps"] - b["center_min_ps"], a["lane"], b["lane"])
                for a, b in permutations(selected, 2)
            )
            row.update(
                independent_spread_ps=dt, interval_latest_lane=late, interval_earliest_lane=early
            )
        measured = row.get(group["budget_scope"])
        row["within_budget"] = None if measured is None else measured <= group["budget_ps"]
        carrier = all(lane.get("carrier_center_min_ps") is not None for lane in selected)
        if carrier:
            row["carrier_independent_spread_ps"] = max(
                a["carrier_center_max_ps"] - b["carrier_center_min_ps"]
                for a, b in permutations(selected, 2)
            )
        if "clock" in group:
            clock = group["clock"]
            if clock not in names:
                raise ValueError(f"Clock {clock} absent from group {group['name']}")
            ref = lanes[clock]
            offsets = {}
            for lane in selected:
                if lane["lane"] == clock:
                    continue
                if ref["center_min_ps"] is None or lane["center_min_ps"] is None:
                    offsets[lane["lane"]] = None
                else:
                    low = lane["center_min_ps"] - ref["center_max_ps"]
                    high = lane["center_max_ps"] - ref["center_min_ps"]
                    offsets[lane["lane"]] = dict(
                        min_ps=low,
                        nominal_ps=lane["center_nominal_ps"] - ref["center_nominal_ps"],
                        max_ps=high,
                        within_budget=max(abs(low), abs(high)) <= group["clock_budget_ps"],
                    )
                    if carrier:
                        item = offsets[lane["lane"]]
                        item["carrier_min_ps"] = (
                            lane["carrier_center_min_ps"] - ref["carrier_center_max_ps"]
                        )
                        item["carrier_nominal_ps"] = (
                            lane["carrier_center_nominal_ps"] - ref["carrier_center_nominal_ps"]
                        )
                        item["carrier_max_ps"] = (
                            lane["carrier_center_max_ps"] - ref["carrier_center_min_ps"]
                        )
                        item["carrier_within_budget"] = (
                            max(abs(item["carrier_max_ps"]), abs(item["carrier_min_ps"]))
                            <= group["clock_budget_ps"]
                        )
            row["relative_to_clock"] = offsets
        output.append(row)
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("groups", type=Path)
    parser.add_argument("flights", type=Path, nargs="+")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--csv", type=Path)
    args = parser.parse_args()
    spec = json.loads(args.groups.read_text())
    sha, lanes = read_lanes([json.loads(file.read_text()) for file in args.flights])
    selected = {n for group in spec["groups"] for n in group["lanes"]} | set(
        spec.get("standalone_pairs", [])
    )
    rows = {n: lanes[n] for n in sorted(selected)}
    if "contact_model" in spec:
        add_contact_delays(rows, spec["contact_model"])
    data = dict(
        native_sha256=sha,
        lanes=rows,
        groups=measure_groups(rows, spec),
        rules=spec.get("rules", {}),
        contact_model=spec.get("contact_model"),
        units="ps and mm",
    )
    args.output.parent.mkdir(exist_ok=True, parents=True)
    args.output.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")
    if args.csv:
        args.csv.parent.mkdir(exist_ok=True, parents=True)
        with args.csv.open("w", newline="") as stream:
            table = csv.DictWriter(
                stream, fieldnames=list(dict.fromkeys(k for row in rows.values() for k in row))
            )
            table.writeheader()
            table.writerows(rows.values())
    print(f"{len(rows)} differential lanes, {len(data['groups'])} groups, board {sha}")


if __name__ == "__main__":
    main()
