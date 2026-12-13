"""Generate grouped proposals around feasible demonstrations and exact geometry labels."""

import numpy as np

from geometry import perceptual_features, point_segment_distance


def make_lanes(x, y, layer):
    lanes, corners = [], []
    for stations, line, active in zip(np.broadcast_to(x, y.shape), y, layer):
        points = np.column_stack((stations, line))
        vector = np.diff(points, axis=0)
        length = np.linalg.norm(vector, axis=-1)
        tangents = np.rad2deg(np.arctan2(vector[:, 1], vector[:, 0]))
        corners.extend(np.abs(np.diff(tangents)))
        lanes.append(np.column_stack((points[:-1], points[1:], active, length)))
    return lanes, corners


def minimum_interlane_gap(lanes):
    """Minimum distance between disjoint same-foil lane segments, or zero at a crossing."""
    def cross(a, b):
        return a[..., 0]*b[..., 1] - a[..., 1]*b[..., 0]

    minimum = 1.0
    for i, left in enumerate(lanes):
        for right in lanes[i+1:]:
            same = left[:, 4, None] == right[:, 4]
            if not np.any(same):
                continue
            a, b, c, d = left[:, :2], left[:, 2:4], right[:, :2], right[:, 2:4]
            ab, cd = (b-a)[:, None], (d-c)[None]
            ca, da = c[None]-a[:, None], d[None]-a[:, None]
            left_sign = cross(ab, ca) * cross(ab, da)
            right_sign = cross(cd, -ca) * cross(cd, b[:, None]-c[None])
            if np.any((left_sign < 0) & (right_sign < 0) & same):
                return 0.0
            endpoint_gap = np.minimum.reduce((point_segment_distance(a, c, d),
                                               point_segment_distance(b, c, d),
                                               point_segment_distance(c, a, b).T,
                                               point_segment_distance(d, a, b).T))
            minimum = min(minimum, float(endpoint_gap[same].min()))
    return minimum


def obstacle_gap(lanes, centers, radii, exact):
    flat = np.concatenate(lanes)
    if not len(centers):
        return np.full(len(flat), 0.5)
    if exact:
        distances = point_segment_distance(centers, flat[:, :2], flat[:, 2:4])
    else:
        mid = 0.5 * (flat[:, :2] + flat[:, 2:4])
        distances = np.linalg.norm(centers[:, None] - mid[None], axis=-1)
    return (distances - radii[:, None]).min(axis=0) - 0.10


def scene(random, options=16, topology=None, blocked=False):
    """Seed a coordinated bus, then sample shifted spines, lane jitter and via rows."""
    count = int(random.choice((2, 2, 3, 4, 5, 6, 8)))
    topology = int(random.integers(3)) if topology is None else topology
    span = float(np.exp(random.uniform(np.log(6), np.log(165))) if topology != 2 else random.uniform(3.8, 17.0))
    x = span * np.array([0, .12, .27, .41, .63, .84, 1.0])
    pitch = random.uniform(.30, .72)
    rails = pitch * (np.arange(count) - .5 * (count - 1))
    rise = random.uniform(-1.6, 1.6)
    y = rails[:, None] + random.uniform(-1, 1) + rise * np.array([0, 0, .25, .56, 1, 1, 1])
    y[:, 0] += random.normal(0, pitch * .14, count)
    y[:, -1] += random.normal(0, pitch * .14, count)
    layer = np.zeros((count, len(x)-1))
    if topology == 2:
        layer[:, 2:] = 1
    demonstration, _ = make_lanes(x, y, layer)
    centers = np.column_stack((random.uniform(.05, .95, 24)*span,
                               random.uniform(y.min()-2.3, y.max()+2.3, 24)))
    radii = random.uniform(.20, .59, len(centers))
    flat = np.concatenate(demonstration)
    good = point_segment_distance(centers, flat[:, :2], flat[:, 2:4]).min(axis=1) > radii + .18
    centers, radii = centers[good], radii[good]
    if blocked:
        row = int(random.integers(count))
        site = int(random.integers(2, 5))
        centers = np.vstack((centers, [x[site], y[row, site] + random.uniform(-.14, .14)]))
        radii = np.append(radii, random.uniform(.13, .32))
    features, scores, feasible = [], [], []
    for option in range(options):
        shifted = y.copy()
        stations = np.broadcast_to(x, y.shape).copy()
        assignment = layer.copy()
        severity = random.uniform(.045, .65)
        if option or blocked:
            # Some choices move the corridor coherently and preserve lane order.
            # Others can be shorter yet sacrifice pitch or the via bank.
            coherent = blocked and random.random() < .58
            jitter = severity * (.17 if coherent else 1.)
            shifted[:, 1:-1] += random.normal(0, jitter, (count, len(x)-2))
            if coherent:
                offset = random.uniform(-1.85, 1.85)
                shifted[:, 1:-1] += offset * np.array([.36, .86, 1, .79, .32])
            else:
                shifted[:, 2:5] += random.normal(0, .68, 3)
            if topology == 2:
                amount = min(span * .05, severity * 1.4)
                stations[:, 2] += random.uniform(-amount, amount, count)
            if topology == 1 and random.uniform() < .42:
                assignment[random.integers(count), 1:4] = 1
        vias = []
        for i, active in enumerate(assignment):
            changes = np.where(active[:-1] != active[1:])[0] + 1
            vias.extend(np.column_stack((stations[i, changes], shifted[i, changes])))
        vias = np.asarray(vias)
        lanes, corners = make_lanes(stations, shifted, assignment)
        separation = np.diff(shifted, axis=0)
        gap = minimum_interlane_gap(lanes)
        spacing_ok = gap >= .235
        via_margin = 1.0
        if len(vias):
            if len(vias) > 1:
                web = np.linalg.norm(vias - np.asarray(vias)[:, None], axis=-1)
                np.fill_diagonal(web, np.inf)
                via_margin = float(web.min() - .36)
            if len(centers):
                seat_gap = np.linalg.norm(np.asarray(vias)[:, None]-centers[None], axis=-1)-radii-.20
                via_margin = min(via_margin, float(seat_gap.min()))
        # Small window of missing reference on the alternate foil only.
        wrong_ref = float(np.mean((assignment != layer)[:, 2:4]))
        exact_margin = float(obstacle_gap(lanes, centers, radii, True).min())
        exact_ok = spacing_ok and via_margin >= 0 and exact_margin >= 0 and wrong_ref == 0
        preview = obstacle_gap(lanes, centers, radii, False)
        features.append(perceptual_features(lanes, vias, corners, preview, [wrong_ref]))
        length = np.asarray([p[:, 5].sum() for p in lanes])
        smooth = np.sum(np.square(np.asarray(corners) / 65.0)) / count
        irregular = np.mean((separation - pitch)**2) / pitch**2
        alignment = np.std(np.asarray(vias)[:, 0]) if len(vias) > 2 and topology == 2 else 0
        neat_cost = (.28 * np.ptp(length) + .45 * irregular + .12 * smooth
                     + .45 * alignment + .055 * length.mean() + .12 * len(vias)/count)
        # Rank feasible plans by organization, then teach a graded near miss signal.
        hard_cost = 5 * max(0, -exact_margin) + 5 * max(0, -via_margin) + 3 * wrong_ref
        hard_cost += 3 * max(0, .235 - gap)
        feasible.append(exact_ok)
        scores.append((3 if exact_ok else -3) - min(neat_cost, 3) - min(hard_cost, 4))
    # A randomly sampled demonstration can still collide at a via seat. Keep
    # a lesson only if the scene has at least one actual admissible plan.
    if not any(feasible):
        return None
    order = random.permutation(options)
    return np.asarray(features)[order], np.asarray(scores, np.float32)[order], np.asarray(feasible)[order]


def make_set(count, seed, topology=None, blocked_fraction=0.0):
    random = np.random.default_rng(seed)
    rows = []
    while len(rows) < count:
        result = scene(random, topology=topology, blocked=random.random() < blocked_fraction)
        if result is not None:
            rows.append(result)
    return tuple(np.stack(part) for part in zip(*rows))
