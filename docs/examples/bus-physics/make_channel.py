"""Generate an explicitly hypothetical installed-channel study from a bound byte."""

import argparse
import json
from pathlib import Path

from cec_toolkit.ddr3_slew import Study


def experiment(study):
    count = study.info["controls"]["cs_n"]["mig"]
    signals = {}
    data = []
    for name, pin in study.info["pins"].items():
        role = pin["role"]
        if role == "DM":
            continue
        if role == "DQ":
            die_pin = f"DQ{len(data)}"
            data.append(name)
        else:
            die_pin = "DQS" if name == study.pair[0] else "DQS#"
        signals[name] = dict(contact=pin["contact"], dram=die_pin, delta_ps=[0.0] * count)
    layout = dict(
        basis="Illustrative 18 mm, 6.5 ps/mm, 50 ohm module. One 12 mm trunk and 6 mm branches. Assumed parasitics and identity DQ order. Replace with verified assembly data.",
        connector=dict(r_ohm=0.05, l_nh=0.55, c_pf=0.3),
        trunk=dict(ps=78.0, ohm=50.0, r_ohm=0.08),
        ranks=[dict(ps=39.0, ohm=50.0, r_ohm=0.04) for _ in range(count)],
        signals=signals,
    )
    cases = {}
    for direction in ("write", "read"):
        base = dict(
            direction=direction,
            rank=0,
            data={},
            other_odt="off",
            dci=40 if direction == "read" else None,
        )
        for refine in (2, 4):
            cases[f"{direction}-strobe-{refine}"] = dict(base, refine=refine)
        for index in range(0, 8, 2):
            cases[f"{direction}-bits-{index}"] = dict(
                base, data={data[index]: 1, data[index + 1]: -1}
            )
        if count == 2:
            cases[f"{direction}-terminate-other"] = dict(base, other_odt="on")
            cases[f"{direction}-second-rank"] = dict(base, rank=1)
    return dict(
        board_sha256=study.digests["board"],
        profile=study.info["profile"],
        layout=layout,
        cases=cases,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path)
    parser.add_argument("experiment", type=Path)
    args = parser.parse_args()
    result = experiment(Study(args.inputs))
    with args.experiment.open("x", encoding="utf8") as dest:
        json.dump(result, dest, indent=2, allow_nan=False)
