"""Typed completed electrical fields and order-preserving physical reductions.

The numerical checkpoint contains actual solved voltages and physical resistor
links, never a preconditioner/native handle or an assumed current distribution.
"""
import numpy as np


def pack_solution(solution):
    from cec_thermal_contacts import MODEL_KEYS, validate_contact_model
    links = solution['links']
    if 'pad_tie_links' not in solution:
        raise ValueError('thermal_finite_pad_tie_ledger_required')
    ties = solution['pad_tie_links']
    validate_contact_model(solution)
    return dict(V=solution['V'], nodes=np.asarray(solution['nodes'], dtype=np.int64),
        endpoints=np.asarray([(a, b) for a, b, _, _ in links], dtype=np.int64).reshape(-1, 2),
        resistance=np.asarray([r for _, _, r, _ in links], dtype=np.float64),
        layer=np.asarray([-1 if lid is None else lid for _, _, _, lid in links], dtype=np.int64),
        accounting=solution['accounting'], pad_tie_ledger_version=1,
        pad_tie_endpoints=np.asarray([(a, b) for a, b, _ in ties], dtype=np.int64).reshape(-1, 2),
        pad_tie_resistance=np.asarray([r for _, _, r in ties], dtype=np.float64),
        **{key: solution[key] for key in MODEL_KEYS})


def validate_pad_tie_ledger(solution):
    """Old checkpoints cannot silently assert that omitted numerical ties were zero."""
    if (type(solution.get('pad_tie_ledger_version')) is not int or
            solution['pad_tie_ledger_version'] != 1 or
            'pad_tie_endpoints' not in solution or 'pad_tie_resistance' not in solution):
        raise ValueError('thermal_finite_pad_tie_ledger_required')
    ends, resistance = solution['pad_tie_endpoints'], solution['pad_tie_resistance']
    if (not isinstance(ends, np.ndarray) or not isinstance(resistance, np.ndarray)
            or ends.dtype.kind not in 'iu' or ends.ndim != 2 or ends.shape[1] != 2
            or resistance.shape != (len(ends),) or not np.isfinite(resistance).all()
            or np.any(resistance <= 0) or np.any(ends < 0)
            or np.any(ends >= len(solution['nodes']))):
        raise ValueError('thermal_finite_pad_tie_ledger_invalid')


def _power_totals(voltage, physical_links, pad_tie_links, terminal, tie_count):
    """Stream each resistor independently; no full link/node array copies."""
    import math
    def power(links):
        return math.fsum((float(voltage[row[0]]) - float(voltage[row[1]])) ** 2 /
            float(row[2]) for row in links)
    physical = power(physical_links)
    numerical = power(pad_tie_links)
    total = physical + numerical
    residual = abs(total - terminal)
    valid = all(math.isfinite(q) and q >= 0 for q in (physical, numerical, total))
    tolerance = max(1e-12, abs(terminal) * 1e-6)
    return dict(physical_copper_barrel_joule_W=physical,
        numerical_pad_tie_joule_W=numerical, matrix_resistor_joule_W=total,
        matrix_energy_residual_W=residual,
        matrix_energy_conserved=bool(valid and math.isfinite(terminal) and residual <= tolerance),
        physical_link_energy_conserved=bool(valid and math.isfinite(terminal)
            and abs(physical-terminal) <= tolerance),
        numerical_pad_tie_edge_count=tie_count,
        numerical_pad_tie_heat_deposited_W=0., numerical_pad_tie_loss_is_physical_heat=False,
        finite_pad_tie_regularization_used=bool(tie_count))


def direct_power_accounting(solution):
    """Native-list ledger without packing a potentially huge completed graph."""
    if 'pad_tie_links' not in solution:
        raise ValueError('thermal_finite_pad_tie_ledger_required')
    return _power_totals(solution['V'], solution['links'], solution['pad_tie_links'],
        solution['accounting']['terminal_work_W'], len(solution['pad_tie_links']))


def power_accounting(solution):
    """Disclose packed regularization power, never deposit it as physical heat."""
    from cec_thermal_contacts import validate_contact_model
    validate_pad_tie_ledger(solution)
    validate_contact_model(solution)
    def links(ends, resistance):
        return ((a, b, r) for (a, b), r in zip(ends, resistance))
    return _power_totals(solution['V'], links(solution['endpoints'], solution['resistance']),
        links(solution['pad_tie_endpoints'], solution['pad_tie_resistance']),
        solution['accounting']['terminal_work_W'], len(solution['pad_tie_resistance']))


def reduce_solution(solution, grid, width_frac, oz_by_layer, current_A, net):
    """Same link equations, endpoint addition order and stable top-512 rank."""
    from cec_thermal_contacts import validate_contact_model
    validate_pad_tie_ledger(solution)
    mapping, count = validate_contact_model(solution)
    from cec_thermal2d import OZ_M, STD_CU_LAYERS
    nodes, endpoints = solution['nodes'], solution['endpoints']
    resistance, layer, voltage = solution['resistance'], solution['layer'], solution['V']
    if (nodes.ndim != 2 or nodes.shape[1] != 2 or endpoints.ndim != 2 or endpoints.shape[1] != 2
            or resistance.shape != layer.shape or len(layer) != len(endpoints)
            or voltage.shape != (len(nodes),) or not np.isfinite(voltage).all()
            or not np.isfinite(resistance).all() or np.any(resistance <= 0)
            or np.any(endpoints < 0) or np.any(endpoints >= len(nodes))):
        raise ValueError('thermal_completed_electrical_solution_shape_or_link_invalid')
    if count < len(nodes):
        low = np.full(count, np.inf)
        high = np.full(count, -np.inf)
        np.minimum.at(low, mapping, voltage)
        np.maximum.at(high, mapping, voltage)
        if np.any(low != high):
            raise ValueError('thermal_completed_exact_contact_voltage_invalid')
    a, b = endpoints.T
    la, ca = nodes[a].T
    lb, cb = nodes[b].T
    currents = (voltage[a] - voltage[b]) / resistance
    power = currents * currents * resistance
    total = float(np.cumsum(power)[-1]) if len(power) else 0.
    q, maps = {}, {}
    endpoint_layer = np.column_stack((la, lb)).ravel()
    endpoint_cell = np.column_stack((ca, cb)).ravel()
    endpoint_heat = np.repeat(.5 * power / grid.cell_area_m2, 2)
    for lid in np.unique(nodes[:, 0]):
        values = np.zeros(grid.nx * grid.ny)
        selected = endpoint_layer == lid
        np.add.at(values, endpoint_cell[selected], endpoint_heat[selected])
        q[int(lid)] = values.reshape(grid.ny, grid.nx)
    J = np.zeros(len(layer))
    widths = np.zeros(len(layer))
    thicknesses = np.zeros(len(layer))
    maxJ = 0.
    maxK = float(np.max(np.abs(currents[layer >= 0])) / grid.cell_m) if np.any(layer >= 0) else 0.
    for lid in np.unique(layer[layer >= 0]):
        selected = np.flatnonzero(layer == lid)
        wm = width_frac.get(int(lid))
        frac = np.ones(len(selected))
        if wm is not None:
            wa, wb = wm.ravel()[ca[selected]], wm.ravel()[cb[selected]]
            frac = np.maximum(np.minimum(np.where(wa > 0, wa, 1.), np.where(wb > 0, wb, 1.)), 1e-3)
        caps = width_frac.get((int(lid), "faces"))
        if caps is not None:
            ia, ib = ca[selected], cb[selected]
            frac = np.minimum(frac, caps[(np.abs(ib-ia) != 1).astype(int), np.minimum(ia, ib)])
        t_cu = max(oz_by_layer.get(int(lid), 1.), 1e-6) * OZ_M
        maxJ = max(maxJ, float(np.max(np.abs(currents[selected]) / grid.cell_m / (t_cu * frac))))
        widths[selected] = grid.grid_mm * frac
        thicknesses[selected] = t_cu * 1e3
        J[selected] = np.abs(currents[selected]) / np.maximum(widths[selected] * thicknesses[selected], 1e-12)
        field = np.zeros(grid.nx * grid.ny)
        np.maximum.at(field, ca[selected], J[selected])
        np.maximum.at(field, cb[selected], J[selected])
        maps[STD_CU_LAYERS.get(int(lid), str(lid))] = field.reshape(grid.ny, grid.nx)
    share = np.abs(currents) / max(abs(float(current_A)), 1e-12)
    rank = J * np.maximum(share, .01)
    # lexsort's final index key preserves Python's stable encounter order.
    chosen = np.lexsort((np.arange(len(layer)), -J, -power, -rank))[:512]
    records = []
    for i in chosen:
        lid = int(layer[i]); ya, xa = divmod(int(ca[i]), grid.nx); yb, xb = divmod(int(cb[i]), grid.nx)
        row = dict(net=net, kind='barrel' if lid < 0 else 'sheet',
            layer=('%s->%s' % (STD_CU_LAYERS.get(int(la[i]), str(la[i])),
                STD_CU_LAYERS.get(int(lb[i]), str(lb[i])))) if lid < 0 else STD_CU_LAYERS.get(lid, str(lid)),
            x_mm=grid.xmin+((xa+xb)/2.+.5)*grid.grid_mm,
            y_mm=grid.ymin+((ya+yb)/2.+.5)*grid.grid_mm,
            current_A=float(abs(currents[i])), current_share=float(share[i]), joule_W=float(power[i]),
            J_A_per_mm2=None if lid < 0 else float(J[i]), effective_width_mm=None if lid < 0 else float(widths[i]))
        if lid >= 0:
            row.update(orientation='x' if ya == yb else 'y', copper_thickness_mm=float(thicknesses[i]))
        records.append(row)
    return q, maxK/1e3, maxJ/1e6, total, maps, records
