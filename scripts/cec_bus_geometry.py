"""Measure native path foils and ordered parallel copper within declared bus guides."""

from collections import Counter
from hashlib import sha256
from itertools import groupby, pairwise
import math
from pathlib import Path

import numpy as np
import pcbnew as pcb
from cec_hf_channel import native_line


def native_runs(native, traces, name, leg=0):
    """Return contiguous same-foil paths with oriented coordinates in source-to-sink order."""
    runs, run = [], []
    for uid in dict.fromkeys(traces[name][leg]):
        item = native.tracks[uid]
        if isinstance(item, pcb.PCB_VIA):
            if run:
                runs.append(run)
                run = []
            continue
        if run and item.GetLayer() != run[-1][0].GetLayer():
            runs.append(run)
            run = []
        run.append((item, np.asarray(native_line(item, pcb, 0.0005).coords)))
    if run:
        runs.append(run)
    for run in runs:
        if len(run) < 2:
            continue
        first, second = run[:2]
        ends = second[1][[0, -1]]
        if (
            np.linalg.norm(ends - first[1][0], axis=1).min()
            < np.linalg.norm(ends - first[1][-1], axis=1).min()
        ):
            run[0] = first[0], first[1][::-1]
        for i in range(1, len(run)):
            item, points = run[i]
            tip = run[i - 1][1][-1]
            distances = np.linalg.norm(points[[0, -1]] - tip, axis=1)
            if distances.min() > 0.002:
                raise ValueError(f"Unresolved native primitive join on {name}")
            if distances[1] < distances[0]:
                run[i] = item, points[::-1]
    return runs


def frame(guide):
    origin, end = np.array([guide["from_mm"], guide["to_mm"]], dtype=float)
    length = np.linalg.norm(end - origin)
    if not np.isfinite([origin, end]).all() or length < 0.01:
        raise ValueError("Guide endpoints must be finite and distinct")
    forward = (end - origin) / length
    return origin, forward, np.array([-forward[1], forward[0]]), length


def project_hashes(board):
    result = {}
    for key, suffix in (("project_sha256", ".kicad_pro"), ("rules_sha256", ".kicad_dru")):
        file = Path(board.GetFileName()).with_suffix(suffix)
        result[key] = sha256(file.read_bytes()).hexdigest() if file.is_file() else None
    return result


def validate_guides(cfg, profile, native):
    if cfg.get("format") != "cec-bus-guides-1":
        raise ValueError("Supply a cec-bus-guides-1 file")
    groups = {g["name"]: g for g in profile["groups"]}
    names = set()
    for guide in cfg["guides"]:
        frame(guide)
        name, order = guide["name"], guide["order"]
        if name in names or not name:
            raise ValueError("Each guide needs a unique name")
        names.add(name)
        group = groups[guide["group"]]
        members = {x if isinstance(x, str) else x["channel"] for x in group["members"]} | {
            group["reference"]
        }
        legs = {leg["net"] for n in members for leg in profile["channels"][n]["legs"]}
        if not set(order) <= legs or len(set(order)) != len(order) or len(order) < 2:
            raise ValueError(
                f"{name}: order must name at least two distinct physical legs of the group"
            )
        dims = [
            guide[k]
            for k in (
                "pitch_mm",
                "capture_mm",
                "alignment_tolerance_mm",
                "sample_mm",
                "min_edge_gap_mm",
            )
        ]
        if not np.isfinite(dims).all() or min(dims) <= 0 or guide["layer"] not in native.layers:
            raise ValueError(f"{name}: invalid guide foil or dimensions")
        if (
            not 0 < guide["max_heading_deg"] < 90
            or guide["capture_mm"] < guide["alignment_tolerance_mm"]
        ):
            raise ValueError(f"{name}: invalid heading limit or capture envelope")
        if guide.get("max_edge_gap_mm", math.inf) < guide["min_edge_gap_mm"]:
            raise ValueError(f"{name}: reversed clearance limits")
    if cfg.get("source_sha256") and cfg["source_sha256"] != native.tag:
        raise ValueError("Guide recipe is pinned to a different native board")
    for key, actual in project_hashes(native.board).items():
        if key in cfg and cfg[key] != actual:
            raise ValueError(f"Guide recipe {key} differs from the source project")


def channel_map(profile):
    return {
        leg["net"]: (name, i)
        for name, ch in profile["channels"].items()
        for i, leg in enumerate(ch["legs"])
    }


def foil_geometry(profile, report, native, traces):
    legs = {}
    for name, ch in profile["channels"].items():
        for i, leg in enumerate(ch["legs"]):
            row = report["channels"][name]["legs"][i]
            result = legs[leg["net"]] = dict(status=row["status"])
            if row["status"] != "ok":
                continue
            items = [native.tracks[u] for u in dict.fromkeys(traces[name][i])]
            tracks = [t for t in items if not isinstance(t, pcb.PCB_VIA)]
            lengths = Counter()
            for t in tracks:
                lengths[t.GetLayerName()] += t.GetLength() / 1e6
            primary = max(lengths, key=lengths.get) if lengths else None
            foils = [foil for foil, _ in groupby(t.GetLayerName() for t in tracks)]
            result.update(
                copper_mm_by_foil=dict(sorted(lengths.items())),
                primary_foil=primary,
                primary_fraction=lengths[primary] / sum(lengths.values()) if primary else 0,
                foil_sequence=foils,
                foil_changes=max(0, len(foils) - 1),
                traversed_vias=len(items) - len(tracks),
            )
    groups = {}
    for group in profile["groups"]:
        names = [
            group["reference"],
            *(x if isinstance(x, str) else x["channel"] for x in group["members"]),
        ]
        nets = [leg["net"] for n in names for leg in profile["channels"][n]["legs"]]
        lengths = Counter()
        for net in nets:
            lengths.update(legs[net].get("copper_mm_by_foil", {}))
        primary = max(lengths, key=lengths.get) if lengths else None
        counts = Counter(
            legs[n]["primary_foil"]
            for n in nets
            if legs[n]["status"] == "ok" and legs[n]["primary_foil"]
        )
        groups[group["name"]] = dict(
            legs=nets,
            primary_foil=primary,
            primary_fraction=lengths[primary] / sum(lengths.values()) if primary else 0,
            primary_foil_by_leg_count=dict(sorted(counts.items())),
            copper_mm_by_foil=dict(sorted(lengths.items())),
            foil_changes=sum(legs[n].get("foil_changes", 0) for n in nets),
            traversed_vias=sum(legs[n].get("traversed_vias", 0) for n in nets),
        )
    return legs, groups


def sustained(mask, step):
    """Projected length only when both bounding stations qualify. A missing station breaks the run."""
    segments = (mask[1:] & mask[:-1]).tolist()
    longest = max((sum(1 for _ in rows) for use, rows in groupby(segments) if use), default=0)
    return dict(total_mm=sum(segments) * step, longest_mm=longest * step)


def measure_guide(guide, runs_by_net):
    origin, u, v, length = frame(guide)
    sample_count = math.ceil(length / guide["sample_mm"]) + 1
    if sample_count > 100000:
        raise ValueError("Use fewer than 100,000 stations per guide")
    pts = np.linspace(0, length, sample_count)
    step = float(pts[1])
    order = guide["order"]
    hits, widths, lane_rows = [], [], {}
    for i, net in enumerate(order):
        target = (i - (len(order) - 1) / 2) * guide["pitch_mm"]
        h, width = np.full(len(pts), np.nan), np.zeros(len(pts))
        ambiguous = np.zeros(len(pts), dtype=bool)
        for run in runs_by_net.get(net, ()):
            for item, xy in run:
                if item.GetLayerName() != guide["layer"]:
                    continue
                along, off = (xy - origin) @ u, (xy - origin) @ v
                for k in range(len(along) - 1):
                    da, dh = along[k + 1] - along[k], off[k + 1] - off[k]
                    if abs(da) < 1e-8 or abs(dh / da) > math.tan(
                        math.radians(guide["max_heading_deg"])
                    ):
                        continue
                    lo, hi = sorted((along[k], along[k + 1]))
                    idx = np.arange(
                        np.searchsorted(pts, lo - 1e-8),
                        np.searchsorted(pts, hi + 1e-8, side="right"),
                    )
                    ys = off[k] + (pts[idx] - along[k]) * dh / da
                    ok = np.abs(ys - target) <= guide["capture_mm"]
                    idx, ys = idx[ok], ys[ok]
                    ambiguous[idx] |= np.isfinite(h[idx]) & (np.abs(ys - h[idx]) > 0.002)
                    # At a joined width transition the wider material bounds the available edge gap.
                    width[idx] = np.maximum(width[idx], item.GetWidth() / 1e6)
                    h[idx] = ys
        h[ambiguous] = np.nan
        delta = h - target
        present = np.isfinite(h)
        aligned = present & (np.abs(delta) <= guide["alignment_tolerance_mm"] + 1e-6)
        lane_rows[net] = dict(
            nominal_offset_mm=target,
            present_stations=int(present.sum()),
            ambiguous_stations=int(ambiguous.sum()),
            aligned=sustained(aligned, step),
            maximum_abs_offset_error_mm=float(np.max(np.abs(delta[present])))
            if present.any()
            else None,
            rms_offset_error_mm=float(np.sqrt(np.mean(delta[present] ** 2)))
            if present.any()
            else None,
        )
        hits.append(h)
        widths.append(width)
    lower, upper = guide["min_edge_gap_mm"], guide.get("max_edge_gap_mm", math.inf)
    all_good = np.ones(len(pts), dtype=bool)
    for i, h in enumerate(hits):
        nominal = lane_rows[order[i]]["nominal_offset_mm"]
        all_good &= np.isfinite(h) & (np.abs(h - nominal) <= guide["alignment_tolerance_mm"] + 1e-6)
    clearance = []
    for i, (a, b) in enumerate(pairwise(order)):
        gap = hits[i + 1] - hits[i] - (widths[i] + widths[i + 1]) / 2
        present = np.isfinite(gap)
        good = present & (gap >= lower - 1e-6) & (gap <= upper + 1e-6)
        all_good &= good
        clearance.append(
            dict(
                legs=[a, b],
                min_cross_section_edge_gap_mm=float(min(gap[present])) if present.any() else None,
                max_cross_section_edge_gap_mm=float(max(gap[present])) if present.any() else None,
                common_stations=int(present.sum()),
                order_reversals=int(((hits[i + 1] < hits[i]) & present).sum()),
                in_spacing_window=sustained(good, step),
            )
        )
    return dict(
        name=guide["name"],
        group=guide["group"],
        foil=guide["layer"],
        length_mm=length,
        stations=len(pts),
        sample_step_mm=step,
        order=order,
        lanes=lane_rows,
        adjacent=clearance,
        all_lanes_aligned_and_spaced=sustained(all_good, step),
    )


def geometry(profile, report, native, traces, config):
    legs, groups = foil_geometry(profile, report, native, traces)
    index = channel_map(profile)
    wanted = {n for g in config["guides"] for n in g["order"]}
    paths = {n: native_runs(native, traces, *index[n]) for n in wanted if legs[n]["status"] == "ok"}
    return dict(
        format="cec-bus-geometry-1",
        native_sha256=native.tag,
        profile_sha256=report.get("profile_sha256"),
        sections_sha256=report.get("sections_sha256"),
        legs=legs,
        groups=groups,
        guides=[measure_guide(g, paths) for g in config["guides"]],
    )
