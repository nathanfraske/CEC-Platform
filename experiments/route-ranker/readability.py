"""A human-weighted rubric for functional groups on native routed copper."""

from collections import defaultdict
import math

import numpy as np

from geometry import point_segment_distance
from native_geometry import samples
from si_policy import geometry_screen


WEIGHTS = dict(side_by_side=50, steady_pitch=25, lane_order=15, smooth_joins=10)


def ordered_crossings(lanes, window, axis, pitch_upper):
    """Count order changes between adjacent stations with both lanes observable."""
    normal = np.array([-axis[1], axis[0]])
    corners = np.asarray([[x, y] for x in window[::2] for y in window[1::2]]) @ axis
    cuts = np.arange(corners.min() + .13, corners.max(), .26)
    previous = {}
    compared = swaps = 0
    for station in cuts:
        observed = defaultdict(list)
        for name, rows in lanes.items():
            start, stop = rows[:, :2] @ axis, rows[:, 2:4] @ axis
            direction = stop-start
            crossing = ((start <= station) != (stop <= station)) & (np.abs(direction) >= .85*rows[:, 5])
            for index in np.flatnonzero(crossing):
                xy = rows[index, :2] + (station-start[index])/direction[index] * (rows[index, 2:4]-rows[index, :2])
                observed[int(rows[index, 4]), name].append(float(xy @ normal))
        layers = defaultdict(list)
        for (foil, name), values in observed.items():
            if len(values) == 1:
                layers[foil].append((name, values[0]))
        current = {}
        for foil, members in layers.items():
            members.sort()
            for i, (a, xa) in enumerate(members):
                for b, xb in members[i+1:]:
                    if abs(xb-xa) > 2*pitch_upper:
                        continue
                    key = foil, a, b
                    sign = xb > xa
                    if key in previous:
                        compared += 1
                        swaps += sign != previous[key]
                    current[key] = sign
        previous = current
    return dict(observations=compared, swaps=int(swaps), score=1-swaps/compared if compared else None)


def score(native, window, profile):
    """Score visible group coherence with declared peers and a project-chosen pitch band.

    Pitch is center-to-center in mm. The order axis is optional because a fan-out
    with no single travel direction may have no sensible set of common cut lines.
    No electrical or manufacturing gate uses the rubric.
    """
    if window is None:
        raise ValueError("Readability needs a designated review window")
    lo, hi = map(float, profile["pitch_band_mm"])
    if not all(math.isfinite(p) for p in (lo, hi)) or not 0 < lo < hi:
        raise ValueError("Use a finite, positive pitch band")
    rows, _, active, _ = native.window(window)
    lanes = dict(zip(active, rows, strict=True))
    focus = tuple(profile.get("focus", native.nets))
    if len(lanes) < 2 or len(set(focus)) != len(focus) or not set(focus) <= lanes.keys():
        raise ValueError("The review window needs the selected routed members and a peer")
    allowed = profile.get("peers", {})
    if set(allowed) - set(focus) or any(set(p) - set(native.nets) for p in allowed.values()):
        raise ValueError("Peers must refer to designated native nets")

    total = covered = steady = 0.
    peer_samples = defaultdict(list)
    by_net = {}
    max_angle = math.cos(math.radians(18.))
    for name in focus:
        lane = lanes[name]
        peers = [p for p in allowed.get(name, lanes) if p != name and p in lanes]
        length = float(lane[:, 5].sum())
        together = 0.
        points, segment = samples(lane, .24)
        weights = lane[segment, 5] / np.bincount(segment)[segment]
        directions = (lane[segment, 2:4]-lane[segment, :2])/lane[segment, 5, None]
        for foil in np.unique(lane[segment, 4]):
            local = lane[segment, 4] == foil
            choices = [(p, lanes[p][lanes[p][:, 4] == foil]) for p in peers]
            choices = [(p, q) for p, q in choices if len(q)]
            if not choices:
                continue
            other = np.concatenate([q for _, q in choices])
            owners = [p for p, q in choices for _ in q]
            parallel = np.abs(directions[local] @ ((other[:, 2:4]-other[:, :2])/other[:, 5, None]).T)
            gap = point_segment_distance(points[local], other[:, :2], other[:, 2:4])
            gap[parallel < max_angle] = np.inf
            nearest = gap.argmin(axis=1)
            for other_index, value, weight in zip(nearest, gap[np.arange(len(nearest)), nearest], weights[local]):
                if lo <= value <= hi:
                    together += weight
                    peer_samples[(foil, *sorted((name, owners[other_index])))].append((value, weight))
        by_net[name] = dict(length_mm=length, grouped_mm=float(together), fraction=float(together/length))
        total += length
        covered += together

    for entries in peer_samples.values():
        pitch, mm = np.asarray(entries).T
        order = np.argsort(pitch)
        middle = pitch[order[np.searchsorted(np.cumsum(mm[order]), mm.sum()/2)]]
        steady += float(mm[np.abs(pitch/middle-1.) <= .20].sum())
    turns = geometry_screen(native.board, focus, {"class": "controlled_impedance"}, window)
    severe = sum(row["fails"] for row in turns["turns"])
    arc_limit = turns["failure_counts"]["arc_radius"]
    order = None
    if "order_axis" in profile:
        axis = np.asarray(profile["order_axis"], float)
        if axis.shape != (2,) or not np.isfinite(axis).all() or np.linalg.norm(axis) == 0:
            raise ValueError("Use a nonzero XY order axis")
        order = ordered_crossings(lanes, window, axis/np.linalg.norm(axis), hi)
    components = dict(side_by_side=float(covered/total), steady_pitch=steady/total,
                      lane_order=order["score"] if order else None,
                      smooth_joins=math.exp(-6*(severe+arc_limit)/total))
    weight = sum(WEIGHTS[k] for k, value in components.items() if value is not None)
    value = 100*sum(v*WEIGHTS[k] for k, v in components.items() if v is not None)/weight
    return dict(score=value, components=components, weights=WEIGHTS, by_net=by_net,
                lane_order=order, sharp_joins=severe, tight_arcs=arc_limit, profile=profile,
                window_mm=window)
