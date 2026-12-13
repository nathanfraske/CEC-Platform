"""Build candidate-ranking examples around real, pinned reference-board routes.

The native routing is a demonstrated choice. Counterfactuals deform only the
interior of a routing window while keeping pad endpoints fixed. Their scores
use geometric proxies. They are not fabricated alternatives or DRC receipts.
"""

import argparse
from hashlib import sha256
from pathlib import Path
from time import perf_counter

import numpy as np

from native_geometry import Native
from receipts import write


def sources(folder):
    layout = "/FPGA-DDR3L/"
    bs = {
        "lower-strobe": (layout+"LDQS_P", layout+"LDQS_N"),
        "upper-strobe": (layout+"UDQS_P", layout+"UDQS_N"),
        "lower-byte": tuple(layout+"DQ"+str(i) for i in range(8)),
        "upper-byte": tuple(layout+"DQ"+str(i) for i in range(8, 16)),
        "dual-clocks": tuple(layout+"CK"+str(i)+"_"+leg for i in (0, 1) for leg in "PN"),
        "command-address": tuple(layout+"A"+str(i) for i in range(6)),
        "rgmii-tx": tuple("/FPGA-MISC/ETH0."+r for r in ("TX0", "TX1", "TX2", "TX3", "TX_CLK", "TX_CTRL")),
        "rgmii-rx": tuple("/FPGA-MISC/ETH0."+r for r in ("RX0", "RX1", "RX2", "RX3", "RX_CLK", "RX_CTRL")),
    }
    oc = {
        "lower-strobe": ("RAM_LDQS+", "RAM_LDQS-"),
        "upper-strobe": ("RAM_UDQS+", "RAM_UDQS-"),
        "lower-byte": tuple("RAM_D"+str(i) for i in range(8)),
        "upper-byte": tuple("RAM_D"+str(i) for i in range(8, 16)),
        "command-address": tuple("RAM_A"+str(i) for i in range(8)),
    }
    csi = {f"csi-{i}-{stem}": tuple(f"/CSI/CSI{i}.{stem}_{leg}" for leg in "PN")
           for i in range(2) for stem in ("CLK", "D0", "D1", "D2", "D3") if i or stem in ("CLK", "D0", "D1")}
    return (
        ("butterstick", folder / "reference-butterstick/hardware/ButterStick_r1.0/ButterStick.kicad_pcb",
         "0694ddfa9824a07f0c6c6981186e45f80187659c", "CERN-OHL-1.2", bs, True),
        ("orangecrab", folder / "reference-orangecrab/hardware/orangecrab_r0.2.1/OrangeCrab.kicad_pcb",
         "c511d569fe2af39467041f888bc231020f40c6ac", "CERN-OHL-1.2", oc, True),
        ("antmicro-cm4", folder / "reference-cm4/cm4-baseboard.kicad_pcb",
         "d248c2921e8e7f4c9b30c96ea5f376d9b2780f1e", "Apache-2.0", csi, False),
    )


def variant_context(domain, random, station, strength):
    xy = np.concatenate([r[:, :4].reshape(-1, 2) for r in domain.lanes])
    axis = int(np.argmax(np.ptp(xy, axis=0)))
    width = max(np.ptp(xy[:, axis]), 1)
    center = xy[:, axis].min() + width * station
    radius = max(.7, width * .28)
    anchors = np.asarray(domain.anchors)
    base, near, missed, _ = domain.preview()
    scores, features, valid = [3.0], [base], [True]
    baseline_gap = float(np.percentile(near, 8)) if len(near) else .30
    baseline_ref = float(np.mean(missed)) if len(missed) else 0.0
    seed_vias = np.asarray([v["center"] for v in domain.vias]).reshape(-1, 2)

    def move(points, amount):
        shifted = points.copy()
        window = np.clip(1 - np.abs(points[:, axis] - center) / radius, 0, 1)
        if len(anchors):
            anchor_clearance = np.linalg.norm(points[:, None] - anchors[None], axis=-1).min(axis=1)
            window *= np.clip(anchor_clearance / .65, 0, 1)
        shifted[:, 1-axis] += amount * (window**2 * (3 - 2*window))
        return shifted

    for i in range(15):
        # One displacement per net also drives its vias, preserving row
        # membership in this abstract geometric counterfactual.
        amount = random.uniform(-strength, strength)
        shifts = amount + random.normal(0, .16 if i % 3 else .34, len(domain.lanes))
        shift_by_net = dict(zip(domain.active, shifts))
        lanes = []
        for rows, displacement in zip(domain.lanes, shifts):
            out = rows.copy()
            out[:, :2] = move(out[:, :2], displacement)
            out[:, 2:4] = move(out[:, 2:4], displacement)
            out[:, 5] = np.linalg.norm(out[:, 2:4] - out[:, :2], axis=1)
            lanes.append(out)
        vias = np.vstack([move(seed_vias[j:j+1], shift_by_net[v["net"]])
                          for j, v in enumerate(domain.vias)]) if len(seed_vias) else seed_vias
        preview, clearance, ref, _ = domain.preview(lanes, vias)
        loss = max(0., baseline_gap - np.percentile(clearance, 8)) if len(clearance) else 0.
        ref_loss = max(0., np.mean(ref) - baseline_ref) if len(ref) else 0.
        bunching = max(0., base[9] - preview[9] - .08)
        skew = max(0., preview[2] - base[2])
        compatible = bool(loss < .04 and ref_loss < .035 and bunching < .03 and skew < .10)
        quality = (1.7 if compatible else -2.3) - 8*loss - 7*ref_loss - 4*bunching - skew
        features.append(preview)
        scores.append(max(-8., quality))
        valid.append(compatible)
    order = random.permutation(len(valid))
    return np.asarray(features)[order], np.asarray(scores, np.float32)[order], np.asarray(valid)[order]


def build(folder, out):
    random = np.random.default_rng(4119)
    splits = {True: [], False: []}
    manifest = []
    for name, board, revision, license_name, groups, train in sources(folder):
        start = perf_counter()
        item = dict(name=name, commit=revision, license=license_name, file=str(board),
                    sha256=sha256(board.read_bytes()).hexdigest(), split="train" if train else "board_holdout",
                    groups=[])
        for group, nets in groups.items():
            domain = Native(board, nets)
            if len(domain.active) < 2:
                continue
            for station, strength in ((.22, .58), (.46, .92), (.72, .72)):
                splits[train].append(variant_context(domain, random, station, strength))
            item["groups"].append(dict(group=group, nets=domain.active, native_ports=domain.ports,
                                       copper_layers=domain.layer_names,
                                       sampled_reference_layers=[domain.layer_names[i] for i in domain.refmap],
                                       via_drill_land_mm=sorted(set((v["drill"], v["land"]) for v in domain.vias)),
                                       variant_windows=3))
        item["feature_seconds"] = perf_counter()-start
        print(name, len(item["groups"]), f"{item['feature_seconds']:.2f}s", flush=True)
        manifest.append(item)
    data = {}
    for train, label in ((True, "train"), (False, "hold")):
        if not splits[train]:
            raise ValueError(f"No reference cases for {label}")
        for key, records in zip(("x", "grade", "pass"), zip(*splits[train])):
            data[label+"_"+key] = np.stack(records)
    np.savez_compressed(out / "references.npz", **data)
    write(out / "reference-manifest.json", dict(boards=manifest, training_groups=len(splits[True]),
                                               heldout_groups=len(splits[False]), variants=16))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--folder", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    build(a.folder, a.out)
