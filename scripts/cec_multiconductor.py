"""Quasi-TEM field extraction and passive multi-conductor channel simulation."""

from functools import lru_cache

import numpy as np
from scipy.sparse import coo_matrix
from scipy.sparse.linalg import splu

from cec_hf_channel import C0, EPS0, mesh_terms, piecewise_grid, stretch


@lru_cache(maxsize=1024)
def extract(section, conductors, guards=(), *, step_mm=.018, extent=8.):
    """Return Maxwell C and external L per metre for rectangular coplanar strips.

    Conductors and guards are tuples of (left_mm, right_mm). Guards are ideal
    grounded metal throughout the uniform section. Discrete fences, radiation,
    slotted planes and via fields require separate evidence.
    """
    if not conductors or section.base_minus_top_mm or step_mm <= 0 or extent < 4:
        raise ValueError("Expected rectangular copper and a valid field box and mesh")
    spans = sorted((*conductors, *guards))
    if any(not np.isfinite([a, z]).all() or a >= z for a, z in spans) or any(
        left[1] >= right[0] for left, right in zip(spans, spans[1:])
    ):
        raise ValueError("Cross-section metal intervals must be finite and disjoint")
    bottom = sum(thickness for thickness, _ in section.below)
    top = sum(thickness for thickness, _ in section.above)
    size = max(bottom, top)
    copper_top = bottom + section.copper_mm
    edges = [p for span in spans for p in span]
    x = piecewise_grid([edges[0] - 1.5 * size, *edges, edges[-1] + 1.5 * size], step_mm)
    x = np.r_[-stretch(-x[0], -edges[0] + extent * size, step_mm)[:0:-1],
              x, stretch(x[-1], edges[-1] + extent * size, step_mm)[1:]]
    y_points = [0., bottom, copper_top, *(bottom - np.cumsum([h for h, _ in section.below]))]
    if section.above:
        y_points.extend(copper_top + np.cumsum([h for h, _ in section.above]))
    else:
        y_points.extend((bottom + section.mask_base_mm, copper_top + section.mask_top_mm,
                         copper_top + max(section.mask_top_mm, section.mask_base_mm) + 1.5 * size))
    y = piecewise_grid(y_points, step_mm)
    if not section.above:
        y = np.r_[y, stretch(y[-1], y[-1] + (extent - 1.5) * size, step_mm)[1:]]

    xx = np.broadcast_to(x[None, :], (len(y), len(x)))
    _, terms, rows, cols, cx, cy = mesh_terms(xx, y)
    er = np.ones(len(cx))
    level = bottom
    for height, dk in section.below:
        er[(cy >= level - height - 1e-12) & (cy < level)] = dk
        level -= height
    if section.above:
        level = bottom
        for index, (height, dk) in enumerate(section.above):
            end = level + height + (section.copper_mm if index == 0 else 0.)
            er[(cy >= level) & (cy < end)] = dk
            level = end
    else:
        over_copper = np.zeros(cx.shape, dtype=bool)
        for a, z in spans:
            over_copper |= (cx >= a) & (cx <= z)
        end = np.where(over_copper, copper_top + section.mask_top_mm, bottom + section.mask_base_mm)
        er[(cy >= bottom) & (cy < end)] = section.mask_er

    in_copper = (y >= bottom - 1e-11) & (y <= copper_top + 1e-11)
    metal = [in_copper[:, None] & ((x >= a - 1e-11) & (x <= z + 1e-11))
             for a, z in (*conductors, *guards)]
    fixed = np.logical_or.reduce(metal)
    fixed[0, :] = fixed[-1, :] = fixed[:, 0] = fixed[:, -1] = True
    free = np.flatnonzero(~fixed.ravel())
    excitations = np.asarray([strip.ravel() for strip in metal[:len(conductors)]], dtype=float).T

    def capacitance(dielectric):
        stiffness = coo_matrix(((terms * dielectric[:, None, None]).ravel(), (rows, cols)),
                               shape=(xx.size, xx.size)).tocsc()
        voltages = excitations.copy()
        rhs = -(stiffness @ excitations)[free]
        voltages[free] = splu(stiffness[free][:, free]).solve(rhs)
        c = (voltages.T @ (stiffness @ voltages)) * EPS0
        return (c + c.T) / 2

    vacuum = capacitance(np.ones_like(er))
    capacitance_matrix = capacitance(er)
    inductance_matrix = np.linalg.solve(vacuum, np.eye(len(vacuum))) / C0**2
    return capacitance_matrix, inductance_matrix


def mixed_mode(pairs, conductors):
    """Orthonormal voltage-wave transform with differential then common per pair."""
    base = np.eye(conductors)
    selected = set()
    rows = []
    for p, n in pairs:
        if p == n or min(p, n) < 0 or max(p, n) >= conductors or {p, n} & selected:
            raise ValueError("Mixed-mode pairs must use distinct, in-range ports")
        rows.extend(((base[p] - base[n]) / np.sqrt(2.), (base[p] + base[n]) / np.sqrt(2.)))
        selected.update((p, n))
    rows.extend(base[i] for i in range(conductors) if i not in selected)
    transform = np.zeros((2 * conductors, 2 * conductors))
    transform[:conductors, :conductors] = transform[conductors:, conductors:] = rows
    return transform


def line_chain(frequency_hz, length_mm, capacitance, inductance, ref_ohm):
    """Calculate a lossless, uniform mode-coupled transfer matrix, left from right."""
    if length_mm < 0 or ref_ohm <= 0:
        raise ValueError("Length and reference impedance must be physical")
    val, u = np.linalg.eigh(inductance / ref_ohm)
    if (val <= 0).any():
        raise ValueError("Inductance is not positive definite")
    root = (u * np.sqrt(val)) @ u.T
    inv = (u / np.sqrt(val)) @ u.T
    delay_sq, basis = np.linalg.eigh(root @ (capacitance * ref_ohm) @ root)
    if (delay_sq <= 0).any():
        raise ValueError("Capacitance is not positive definite")
    delay = np.sqrt(delay_sq)
    phase = 2 * np.pi * np.asarray(frequency_hz)[:, None] * length_mm * .001 * delay
    voltage, current = root @ basis, inv @ basis
    cos, sine = np.cos(phase), 1j * np.sin(phase)

    def block(left, diagonal, right):
        return (left[None, :, :] * diagonal[:, None, :]) @ right.T

    return np.concatenate((
        np.concatenate((block(voltage, cos, current), block(voltage, sine / delay, voltage)), axis=2),
        np.concatenate((block(current, sine * delay, current), block(current, cos, voltage)), axis=2),
    ), axis=1)


def discontinuity_chain(frequency_hz, conductors, ref_ohm, *, inductance_nh, pad_pf,
                        stub_mm=0., stub_ohm=50., stub_ps_mm=6.4):
    """Symmetric series-L/pad-C transition with an optional open barrel stub."""
    values = [inductance_nh, pad_pf, stub_mm, stub_ohm, stub_ps_mm, ref_ohm]
    if any(not np.isfinite(val) or val < 0 for val in values) or min(ref_ohm, stub_ohm) <= 0:
        raise ValueError("Invalid via equivalent circuit")
    w = 2 * np.pi * np.asarray(frequency_hz)
    identity = np.eye(2 * conductors, dtype=complex)
    series = np.repeat(identity[None, :, :], len(w), axis=0)
    shunt = series.copy()
    eye = np.eye(conductors)
    series[:, :conductors, conductors:] = (1j * w * inductance_nh * 1e-9 / (2 * ref_ohm))[:, None, None] * eye
    susceptance = w * pad_pf * 1e-12 + np.tan(w * stub_mm * stub_ps_mm * 1e-12) / stub_ohm
    shunt[:, conductors:, :conductors] = (1j * ref_ohm * susceptance)[:, None, None] * eye
    return series @ shunt @ series


def delay_chain(frequency_hz, ref_ohm, delays_ps):
    """Matched per-leg delay at a port for PCB or package asymmetry."""
    delays_ps = np.asarray(delays_ps, dtype=float)
    if delays_ps.ndim != 1 or not np.isfinite(delays_ps).all() or np.min(delays_ps) < 0 or ref_ohm <= 0:
        raise ValueError("Invalid per-leg delay")
    phase = 2 * np.pi * np.asarray(frequency_hz)[:, None] * delays_ps * 1e-12
    eye = np.eye(len(delays_ps))
    c = np.cos(phase)[:, :, None] * eye
    s = 1j * np.sin(phase)[:, :, None] * eye
    return np.concatenate((np.concatenate((c, s), axis=2), np.concatenate((s, c), axis=2)), axis=1)


def scattering(chain):
    """Convert a voltage/current cascade to equal-reference travelling waves."""
    n = chain.shape[-1] // 2
    a, b, c, d = chain[:, :n, :n], chain[:, :n, n:], chain[:, n:, :n], chain[:, n:, n:]
    eye = np.broadcast_to(np.eye(n), a.shape)
    left = np.concatenate((np.concatenate((eye, -a-b), axis=2),
                           np.concatenate((-eye, -c-d), axis=2)), axis=1)
    right = np.concatenate((np.concatenate((-eye, a-b), axis=2),
                            np.concatenate((-eye, c-d), axis=2)), axis=1)
    return np.linalg.solve(left, right)
