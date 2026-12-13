"""Raster congestion estimates for proposing and ranking PCB routing corridors.

A blocked cell represents a conductor center prohibited by existing copper,
drills or a rule area for the subject width. Future demand can come from pad
escapes, an approximate route plan or held-out routed neighbors. Keep these
estimates separate from the native clearance and signal-integrity checks.
"""
from dataclasses import dataclass

import numpy as np
from scipy.ndimage import distance_transform_edt, gaussian_filter


@dataclass(frozen=True)
class CorridorPressure:
    available_width_mm: np.ndarray
    projected_demand: np.ndarray
    penalty: np.ndarray


ROUTE_TIERS = {
    "rf": 0,
    "pair": 0,
    "forwarded_clock": 0,
    "decoupling": 0,
    "hot_loop": 0,
    "kelvin": 0,
    "constrained_power": 0,
    "power": 1,
    "ordinary": 2,
}


def estimate_for_role(blocked, step_mm, demand_by_role, subject, **options):
    """Price requested capacity according to the routed circuit's role.

    Demands contain unrouted neighbors only. A lower-priority request pays for
    consuming a tight corridor needed by a higher-priority group. Copper
    obstacles, group conflicts, and the request's own electrical limits remain
    independent constraints.
    """
    subject_tier = ROUTE_TIERS[subject]
    demand = np.zeros(np.shape(blocked), dtype=float)
    for role, bitmap in demand_by_role.items():
        tier = ROUTE_TIERS[role]
        values = np.asarray(bitmap, dtype=float)
        if values.shape != demand.shape or not np.isfinite(values).all() or (values < 0).any():
            raise ValueError("Each role needs a finite, nonnegative demand raster on this grid")
        if tier < subject_tier:
            demand += (2.5 + 1.5 * (subject_tier - tier - 1)) * values
        elif tier == subject_tier:
            demand += .55 * values
    return estimate(blocked, step_mm, demand, **options)


def estimate(blocked, step_mm, future_demand=None, *, passage_mm=.8, spread_mm=.65):
    """Estimate scarcity from free opening width, weighted by future use."""
    blocked = np.asarray(blocked, dtype=bool)
    if blocked.ndim != 2 or min(blocked.shape) < 2 or step_mm <= 0 or passage_mm <= 0 or spread_mm <= 0:
        raise ValueError("Use a two-dimensional routing grid and positive dimensions")
    if future_demand is None:
        demand = np.zeros(blocked.shape)
    else:
        demand = np.asarray(future_demand, dtype=float)
        if demand.shape != blocked.shape or np.any(demand < 0) or not np.isfinite(demand).all():
            raise ValueError("Future demand must be finite, nonnegative and aligned with the grid")
        demand = gaussian_filter(demand, spread_mm / step_mm, mode="constant")
    # Padding treats the review window as a boundary of the planning problem.
    width = 2 * step_mm * distance_transform_edt(np.pad(~blocked, 1))[1:-1, 1:-1]
    width = np.maximum(width - step_mm, 0.)
    scarcity = np.maximum(0., 1. - width / passage_mm)
    pressure = scarcity**2 * (1. + demand)
    pressure[blocked] = np.inf
    return CorridorPressure(width, demand, pressure)


def path_exposure(points, xs, ys, pressure):
    """Length-weighted capacity use, sampling the conductor centerline."""
    points = np.asarray(points,dtype=float)
    if points.ndim!=2 or points.shape[1]!=2 or len(points)<2:
        raise ValueError("A reserved path needs at least two XY points")
    cell = min(xs[1]-xs[0],ys[1]-ys[0])
    used, total = 0., 0.
    for a,b in zip(points,points[1:]):
        span = float(np.linalg.norm(b-a))
        if span==0:
            continue
        samples = max(1,int(np.ceil(span / (.5 * cell))))
        positions = a + ((np.arange(samples)+.5)/samples)[:,None]*(b-a)
        i = np.rint((positions[:,0]-xs[0])/(xs[1]-xs[0])).astype(int)
        j = np.rint((positions[:,1]-ys[0])/(ys[1]-ys[0])).astype(int)
        if np.any(i<0) or np.any(j<0) or np.any(i>=len(xs)) or np.any(j>=len(ys)):
            return float("inf")
        hits = pressure.penalty[j,i]
        if not np.isfinite(hits).all():
            return float("inf")
        used += float(np.mean(hits))*span
        total += span
    return used / total if total else 0.
