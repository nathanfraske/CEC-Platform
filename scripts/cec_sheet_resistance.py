"""Bounded two-terminal sheet screen; no PCB, ampacity or thermal admission.

The caller supplies explicit raster geometry, ideal electrode masks and material
conditions. Each orthogonal square-cell link has conductance thickness/rho.
Insulating exposed edges and ideal full-area electrodes are modeling choices,
not manufacturing or contact-resistance guarantees. Raster/phase convergence
and the physical boundary justification remain the caller's responsibility.
"""
from __future__ import annotations

import math
import warnings

import numpy as np
from scipy.ndimage import label
import scipy.sparse as sparse
from scipy.sparse.linalg import MatrixRankWarning, spsolve


def _positive(value, name):
    if type(value) not in (int, float):
        raise ValueError(f'positive_finite_{name}_required')
    try:
        converted = float(value)
    except OverflowError as exc:
        raise ValueError(f'positive_finite_{name}_required') from exc
    if not math.isfinite(converted) or converted <= 0:
        raise ValueError(f'positive_finite_{name}_required')
    return converted


def solve(mask, source, sink, *, mesh_mm, thickness_m, rho_ohm_m,
          current_amps, max_nodes=200000, residual_tolerance=1e-8):
    """Solve one connected sheet and refuse invalid/inconsistent observations.

    Native geometry extraction is deliberately separate from this numeric core.
    The caller must impose a wall-time limit around the sparse solver; inventory
    bounds here constrain problem size, not elapsed runtime. Returned density is
    the maximum adjacent *link component*, not a vector magnitude or certified
    physical peak. Nothing in this function establishes a safe temperature.
    """
    mesh = _positive(mesh_mm, 'mesh_mm')
    thickness = _positive(thickness_m, 'thickness_m')
    rho = _positive(rho_ohm_m, 'rho_ohm_m')
    amps = _positive(current_amps, 'current_amps')
    tol = _positive(residual_tolerance, 'residual_tolerance')
    cross_section = mesh * 1e-3 * thickness
    if not math.isfinite(cross_section) or cross_section <= 0:
        raise ValueError('finite_positive_sheet_link_cross_section_required')
    if tol > 1e-6 or type(max_nodes) is not int or not 2 <= max_nodes <= 500000:
        raise ValueError('bounded_sheet_solver_limits_required')
    arrays = [np.asarray(q) for q in (mask, source, sink)]
    if any(q.dtype != np.bool_ or q.ndim != 2 for q in arrays):
        raise ValueError('two_dimensional_boolean_sheet_masks_required')
    mask, source, sink = arrays
    if source.shape != mask.shape or sink.shape != mask.shape or mask.size > 4000000:
        raise ValueError('bounded_matching_sheet_masks_required')
    n = int(mask.sum())
    if not 2 <= n <= max_nodes:
        raise ValueError('sheet_node_inventory_bound')
    if not source.any() or not sink.any() or np.any(source & sink):
        raise ValueError('nonempty_disjoint_sheet_electrodes_required')
    if np.any((source | sink) & ~mask):
        raise ValueError('sheet_electrodes_must_be_inside_supplied_copper')
    if label(mask)[1] != 1:
        raise ValueError('explicit_single_connected_sheet_required')
    conductance = thickness / rho
    if not math.isfinite(4 * conductance) or conductance <= 0:
        raise ValueError('finite_sheet_conductance_required')
    ids = np.full(mask.shape, -1, dtype=np.int64)
    ids[mask] = np.arange(n)
    a, b = [], []
    for present, u, v in (
        (mask[:, :-1] & mask[:, 1:], ids[:, :-1], ids[:, 1:]),
        (mask[:-1, :] & mask[1:, :], ids[:-1, :], ids[1:, :]),
    ):
        a.append(u[present])
        b.append(v[present])
    a, b = np.concatenate(a), np.concatenate(b)
    diagonal = np.bincount(np.concatenate((a, b)), minlength=n) * conductance
    matrix = sparse.csr_matrix((
        np.concatenate((diagonal, np.full(2 * len(a), -conductance))),
        (np.concatenate((np.arange(n), a, b)), np.concatenate((np.arange(n), b, a))),
    ), shape=(n, n))
    s, t = ids[source], ids[sink]
    known = np.concatenate((s, t))
    free = np.setdiff1d(np.arange(n), known)
    potential = np.zeros(n)
    potential[s] = 1.
    if free.size:
        with warnings.catch_warnings():
            warnings.simplefilter('error', MatrixRankWarning)
            potential[free] = spsolve(matrix[free][:, free],
                -matrix[free][:, known] @ potential[known])
    if not np.isfinite(potential).all() or potential.min() < -tol or potential.max() > 1 + tol:
        raise ValueError('sheet_potential_or_maximum_principle_failure')
    flux = matrix @ potential
    entering, leaving = float(flux[s].sum()), float(-flux[t].sum())
    if not math.isfinite(entering) or entering <= 0 or not math.isfinite(leaving) or leaving <= 0:
        raise ValueError('positive_finite_sheet_terminal_current_required')
    current_error = abs(entering - leaving) / entering
    kcl_error = float(np.max(np.abs(flux[free])) / entering) if free.size else 0.
    scale = amps / entering
    expected = amps * scale
    resistance = 1. / entering
    if not all(math.isfinite(q) and q > 0 for q in (scale, expected, resistance)):
        raise ValueError('finite_positive_sheet_voltage_and_power_required')
    potential *= scale
    try:
        with np.errstate(over='raise', divide='raise', invalid='raise'):
            link_current = conductance * (potential[a] - potential[b])
            power = float(np.sum(link_current ** 2 / conductance))
            density = np.abs(link_current) / cross_section / 1e6
    except FloatingPointError as exc:
        raise ValueError('finite_sheet_link_current_power_and_density_required') from exc
    if not np.isfinite(density).all() or not math.isfinite(power):
        raise ValueError('finite_sheet_link_current_power_and_density_required')
    energy_error = abs(power - expected) / expected
    if not all(math.isfinite(q) and q <= tol for q in (current_error, kcl_error, energy_error)):
        raise ValueError('sheet_current_kcl_or_energy_residual_failed')
    per_node = np.zeros(n)
    np.maximum.at(per_node, a, density)
    np.maximum.at(per_node, b, density)
    field = np.full(mask.shape, np.nan)
    field[mask] = per_node
    observed = dict(R_ohm=resistance, voltage_drop_V=scale, Joule_W=power,
        source_A=amps, sink_A=leaving * scale, relative_current_error=current_error,
        max_free_node_kcl_relative=kcl_error, energy_error=energy_error,
        max_link_J_A_mm2=float(density.max()), nodes=n,
        electrode_cells=dict(source=len(s), sink=len(t)), residual_tolerance=tol,
        numerical_receiving_ok=True, boundary_model='ideal_area_electrodes_insulating_exposed_edges',
        density_is_vector_magnitude=False, peak_converged=False,
        ampacity_or_thermal_or_release_qualified=False)
    return observed, field


def receive_runs(records, *, expected_context, meshes_mm, phases_cells,
                 contacts, residual_tolerance=1e-8):
    """Receive one explicit mesh/phase portfolio without mixing model epochs.

    This pure receiver compares *provided* context pins. The caller must verify
    them against real source, producer and field files before calling it. It
    refuses omitted/duplicate runs, changed contacts/materials/geometry/loads,
    and inconsistent conservation/power observations. Reported convergence is
    sensitivity evidence, never a rigorous error interval or physical rating.
    """
    required = {'source','code_epoch','policy','current_contract','roi_mm','material','geometry'}
    if set(expected_context) != required or type(records) is not list or not 1 <= len(records) <= 128:
        raise ValueError('explicit_bounded_sheet_evidence_context_required')
    meshes = [_positive(q, 'mesh_mm') for q in meshes_mm]
    phases = [tuple(q) for q in phases_cells]
    if (not meshes or len(set(meshes)) != len(meshes) or not phases
            or len(set(phases)) != len(phases) or any(len(q) != 2 or any(
                type(v) not in (int,float) or not math.isfinite(v) or not 0 <= v < 1
                for v in q) for q in phases)
            or not contacts or len(contacts) > 32):
        raise ValueError('unique_mesh_phase_and_contact_inventory_required')
    tol = _positive(residual_tolerance, 'residual_tolerance')
    if tol > 1e-6:
        raise ValueError('bounded_sheet_residual_tolerance_required')
    amps = _positive(expected_context['current_contract']['amps'], 'current_amps')
    wanted = {(h,phase) for h in meshes for phase in phases}
    actual = {}
    max_residual = 0.
    for record in records:
        if record.get('schema') != 2 or any(record.get(key) != value
                for key,value in expected_context.items()):
            raise ValueError('sheet_source_material_geometry_or_code_epoch_mismatch')
        key = (record['mesh_mm'],tuple(record['phase_cells']))
        if key not in wanted or key in actual:
            raise ValueError('sheet_run_inventory_mismatch')
        cases = record['source_cases']
        if len(cases) != len(contacts) or {q['contact'] for q in cases} != set(contacts):
            raise ValueError('sheet_terminal_identity_mismatch')
        by_contact = {}
        for row in cases:
            if row['pad_uuid'] != contacts[row['contact']]:
                raise ValueError('sheet_terminal_identity_mismatch')
            r,v,power,entering,leaving = [_positive(row[name],name) for name in
                ('R_ohm','voltage_drop_V','Joule_W','source_A','sink_A')]
            density = row['max_link_J_A_mm2']
            if not math.isfinite(density) or density < 0:
                raise ValueError('finite_sheet_density_required')
            checks = [row[q] for q in ('relative_current_error','max_free_node_kcl_relative','energy_error')]
            if any(not math.isfinite(q) or q < 0 or q > tol for q in checks):
                raise ValueError('sheet_conservation_receiving_failed')
            if (row['numerical_receiving_ok'] is not True
                    or not 0 < row['residual_tolerance'] <= tol
                    or row['density_is_vector_magnitude'] is not False
                    or row['peak_converged'] is not False
                    or row['ampacity_or_thermal_or_release_qualified'] is not False):
                raise ValueError('sheet_observation_claim_or_tolerance_mismatch')
            expected_power = amps * v
            expected_joule = amps * amps * r
            expected_voltage = amps * r
            if not all(math.isfinite(q) and q > 0 for q in
                    (expected_power,expected_joule,expected_voltage)):
                raise ValueError('finite_positive_sheet_derived_observations_required')
            derived = (entering/amps, leaving/amps, power/expected_power,
                power/expected_joule, v/expected_voltage)
            if any(not math.isfinite(q) or abs(q-1) > tol for q in derived):
                raise ValueError('sheet_independent_current_voltage_power_mismatch')
            max_residual = max(max_residual,*checks)
            by_contact[row['contact']] = row
        actual[key] = by_contact
    if set(actual) != wanted:
        raise ValueError('sheet_run_inventory_mismatch')
    refinement = []
    ordered = sorted(meshes,reverse=True)
    for phase in phases:
        for coarse,fine in zip(ordered,ordered[1:]):
            refinement.append(dict(phase_cells=list(phase),coarse_mm=coarse,fine_mm=fine,
                relative_R_changes={name:abs(actual[fine,phase][name]['R_ohm'] /
                    actual[coarse,phase][name]['R_ohm']-1) for name in contacts},
                relative_peak_component_J_changes={name:abs(
                    actual[fine,phase][name]['max_link_J_A_mm2'] /
                    actual[coarse,phase][name]['max_link_J_A_mm2']-1)
                    if actual[coarse,phase][name]['max_link_J_A_mm2'] else None for name in contacts}))
    spread = []
    for h in ordered:
        ranges = {}
        for name in contacts:
            values = [actual[h,phase][name]['R_ohm'] for phase in phases]
            ranges[name] = dict(min_ohm=min(values),max_ohm=max(values),
                relative_span=(max(values)-min(values))/min(values))
        spread.append(dict(mesh_mm=h,contact_R_ranges=ranges))
    return dict(numerical_runs_received=True,runs=len(records),contacts=contacts,
        maximum_conservation_residual=max_residual,refinement=refinement,phase_spread=spread,
        rigorous_error_interval=False,peak_converged=False,
        physical_current_thermal_or_release_qualified=False)
