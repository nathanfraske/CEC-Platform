"""Quasistatic energy of one closed, directed filament with finite cross sections."""

from dataclasses import dataclass
from functools import lru_cache
from itertools import pairwise
import math

import numpy as np

from .signal_graph import Unmeasured


@dataclass(frozen=True)
class Segment:
    a: tuple
    b: tuple
    gmd: float
    part: str
    item: str


def polyline(points, gmd, part, item):
    if not math.isfinite(gmd) or gmd <= 0:
        raise Unmeasured("invalid_filament_cross_section")
    points = list(map(tuple, points))
    return [Segment(a, b, gmd, part, item) for a, b in pairwise(points) if a != b]


@lru_cache(maxsize=256)
def rectangle_gmd(width, thickness):
    """Geometric mean distance of two uniform samples of a rectangle, in mm."""
    if min(width, thickness) <= 0 or not math.isfinite(width + thickness):
        raise Unmeasured("missing_conductor_dimensions")
    # Each absolute coordinate difference has triangular density 2(1-u)
    # on the unit interval. Gauss nodes avoid the integrable log singularity.
    x, w = np.polynomial.legendre.leggauss(32)
    u = (x + 1) / 2
    p = w * (1 - u)
    return math.exp(float(p @ np.log(np.hypot(width * u[:, None], thickness * u)) @ p))


def _energy(segments, step):
    """Integrate the inner segment analytically, the outer with Gauss panels.

    Distances are in mm. mu0/(4*pi) times one mm is 0.1 nH. The dot
    product keeps return cancellation and all cross terms, including those
    between different launches. The regularizer is exact for the specified
    filament model and approximate for the physical three-dimensional wire.
    """
    ends = np.asarray([s.b for s in segments], dtype=float)
    starts = np.asarray([s.a for s in segments], dtype=float)
    radii = np.asarray([s.gmd for s in segments])
    delta = ends - starts
    length = np.linalg.norm(delta, axis=1)
    if not np.all(np.isfinite(length) & (length > 0)):
        raise Unmeasured("invalid_loop_segment")
    tangent = delta / length[:, None]
    if np.sum(length) / step > 10_000_000 / len(length):
        raise Unmeasured("loop_quadrature_budget")
    counts = np.maximum(1, np.ceil(length / step)).astype(int)
    if 4 * int(counts.sum()) * len(length) > 40_000_000:
        raise Unmeasured("loop_quadrature_budget")
    roots, weights = np.polynomial.legendre.leggauss(4)
    idx = np.repeat(np.arange(len(length)), counts)
    stations = np.arange(len(idx)) - np.repeat(np.cumsum(counts) - counts, counts)
    u = (stations[:, None] + (1 + roots) / 2) / counts[idx, None]
    xyz = starts[idx, None, :] + u[:, :, None] * delta[idx, None, :]
    dl = length[idx, None] / counts[idx, None] * weights / 2
    owner = np.repeat(idx, len(roots))
    xyz = xyz.reshape((-1, 3))
    dl = dl.ravel()
    integral = np.zeros((len(length), len(length)))
    for start in range(0, len(owner), 128):
        sl = slice(start, start + 128)
        i = owner[sl]
        d = xyz[sl, None, :] - starts
        along = np.einsum("ijk,jk->ij", d, tangent)
        normal = d - along[:, :, None] * tangent
        rho = np.sqrt(np.einsum("ijk,ijk->ij", normal, normal) + radii[i, None] * radii)
        inner = np.arcsinh(along / rho) + np.arcsinh((length - along) / rho)
        projection = np.einsum("ik,jk->ij", tangent[i], tangent)
        np.add.at(integral, i, dl[sl, None] * projection * inner)
    # Replace each diagonal by the exact regularized straight-segment self term.
    diag = 2 * (length * np.arcsinh(length / radii) - np.hypot(length, radii) + radii)
    np.fill_diagonal(integral, diag)
    result = (integral + integral.T) * 0.05
    names, labels = np.unique([s.part for s in segments], return_inverse=True)
    group = np.eye(len(names))[labels]
    blocks = group.T @ result @ group
    total = float(blocks.sum())
    if not math.isfinite(total) or total <= 0:
        raise Unmeasured("invalid_loop_energy")
    return dict(
        panel_mm=step,
        panels=len(idx),
        estimate_nH=total,
        parts=names.tolist(),
        partial_matrix_nH=blocks.tolist(),
        signed_cross_terms_nH=float(total - np.trace(blocks)),
    )


def inductance(segments, tolerance):
    if (
        len(segments) < 3
        or len(segments) > 3500
        or any(a.b != b.a for a, b in pairwise([*segments, segments[0]]))
    ):
        raise Unmeasured("loop_not_closed_or_over_budget")
    if not 0 < tolerance <= 0.1:
        raise Unmeasured("invalid_quadrature_tolerance")
    levels = [_energy(segments, h) for h in (0.5, 0.25, 0.125)]
    changes = [abs(a["estimate_nH"] / b["estimate_nH"] - 1) for a, b in pairwise(levels)]
    converged = max(changes) <= tolerance
    return dict(
        total_loop_nH=levels[-1]["estimate_nH"] if converged else None,
        converged=converged,
        tolerance_fraction=tolerance,
        relative_changes=changes,
        quadrature=levels,
        scope="Declared closed filament only. Convergence tests quadrature at fixed geometry.",
    )
