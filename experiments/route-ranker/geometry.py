"""Geometry shared by generated routing exercises and native KiCad replay.

Lengths and coordinates are in mm. The preview is intentionally approximate.
It can order costly checks, but cannot certify an editable route.
"""

import numpy as np


FEATURES = (
    "log_length_per_lane", "direct_ratio", "length_spread", "turns_per_mm",
    "corner_95_deg", "vias_per_lane", "used_layers", "cross_layer_fraction",
    "near_parallel_fraction", "median_neighbor_pitch", "pitch_variation",
    "via_row_scatter", "sample_near_obstacle", "sample_obstacle_margin",
    "sample_reference_loss", "lane_count",
)


def point_segment_distance(points, starts, ends):
    vector = ends - starts
    relative = points[:, None] - starts[None, :]
    position = (relative * vector).sum(axis=-1) / np.maximum((vector**2).sum(-1), 1e-14)
    delta = relative - np.clip(position, 0, 1)[..., None] * vector
    return np.linalg.norm(delta, axis=-1)


def perceptual_features(lanes, vias, corners, margin=(), references=()):
    """Encode a group of lane segments (p0, p1, layer, mm) and local via positions."""
    lengths = np.array([np.asarray(rows)[:, 5].sum() for rows in lanes])
    total = max(float(lengths.sum()), 0.01)
    all_segments = np.concatenate(lanes)
    layer_keys = np.unique(all_segments[:, 4])
    major_layer_share = max(all_segments[all_segments[:, 4] == layer, 5].sum() for layer in layer_keys) / total
    direct = np.mean([np.ptp(np.vstack((rows[:, :2], rows[:, 2:4])), axis=0).max()
                      for rows in lanes])
    angles = np.asarray(corners) if len(corners) else np.zeros(1)

    # Fixed-count length-weighted observations avoid rewarding extra tessellation.
    neighbor_distances, near_parallel = [], []
    for lane_number, rows in enumerate(lanes):
        if len(lanes) == 1:
            break
        distance = 0.5 * (rows[:, :2] + rows[:, 2:4])
        cumulative = np.cumsum(rows[:, 5])
        stations = cumulative[-1] * (np.arange(40) + 0.5) / 40
        selected = np.searchsorted(cumulative, stations)
        direction = rows[:, 2:4] - rows[:, :2]
        direction /= np.maximum(np.linalg.norm(direction, axis=1), 1e-12)[:, None]
        others = np.concatenate([r for i, r in enumerate(lanes) if i != lane_number])
        gaps = point_segment_distance(distance[selected], others[:, :2], others[:, 2:4])
        gaps[rows[selected, 4, None] != others[:, 4]] = np.inf
        index = np.argmin(gaps, axis=1)
        pitch = gaps[np.arange(len(index)), index]
        tangent = others[index, 2:4] - others[index, :2]
        tangent /= np.maximum(np.linalg.norm(tangent, axis=1), 1e-12)[:, None]
        aligned = np.abs((direction[selected] * tangent).sum(axis=1)) > 0.94
        near_parallel.extend((aligned & (pitch < 0.9)).tolist())
        neighbor_distances.extend(pitch[aligned & np.isfinite(pitch)].tolist())

    gaps = np.asarray(neighbor_distances or [1.5])
    row_scatter = 0.0
    if len(vias) > 2:
        seats = np.asarray(vias)
        axis = int(np.argmax(np.ptp(seats, axis=0)))
        spread = np.ptp(seats[:, axis])
        bands = [seats]
        if spread > 4.0:
            side = seats[:, axis] < (seats[:, axis].min() + spread / 2)
            bands = [seats[side], seats[~side]]
        scatter = []
        for bank in bands:
            if len(bank) > 2:
                centered = bank - bank.mean(axis=0)
                scatter.append(np.linalg.svd(centered, compute_uv=False)[-1] / np.sqrt(len(bank)))
        row_scatter = float(np.mean(scatter)) if scatter else 0.0
    obstacles = np.asarray(margin) if len(margin) else np.asarray([0.30])

    return np.asarray((
        np.log1p(total / len(lanes)), np.clip(lengths.mean() / max(direct, .1), 0, 5),
        np.log1p(np.ptp(lengths)), min(3, (angles > 30).sum() / total),
        np.percentile(angles, 95) / 90, len(vias) / len(lanes), len(layer_keys) / 8,
        1 - major_layer_share, np.mean(near_parallel) if near_parallel else 0,
        min(3, np.median(gaps)), min(3, np.percentile(gaps, 80) - np.percentile(gaps, 20)),
        min(3, row_scatter), np.mean(obstacles < .05), np.clip(np.percentile(obstacles, 10), -.6, .6),
        np.mean(references) if len(references) else 0.0, len(lanes) / 8,
    ), dtype=np.float32)


def cost_baselines(features):
    """Two deterministic orderings over the exact same proposals."""
    f = np.moveaxis(features, -1, 0)
    wire = f[0] + .10 * f[5] + .035 * f[3]
    geometric = (
        wire + .20 * f[1] + .14 * f[2] + .14 * f[4] + .28 * f[7]
        - .31 * f[8] + .15 * f[10] + .37 * f[11]
        + 1.65 * f[12] - .63 * f[13] + 2.25 * f[14]
    )
    return np.stack((-wire, -geometric), axis=-1)


def predict(features, weights):
    """Run a trained model using portable NumPy weights."""
    if tuple(weights["features"]) != FEATURES:
        raise ValueError("Model feature schema does not match the geometry preview")
    values = np.clip((features - weights["mean"]) / weights["scale"], -6, 6)
    for layer in (0, 1, 2):
        values = values @ weights[f"weight{layer}"].T + weights[f"bias{layer}"]
        if layer < 2:
            values = np.maximum(values, 0.)
    return values[..., 0]
