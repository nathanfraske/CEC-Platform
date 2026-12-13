"""Current-conserving branch boundary conditions, not contact ampacity proof."""

import math


def branch_cells(branches, select, total_A, *, contacts=None):
    if type(branches) is not list or not branches:
        raise ValueError("explicit_nonempty_terminal_branches_required")
    result = {}
    for row in branches:
        amps = row.get("amps")
        if (
            type(amps) not in (int, float)
            or not math.isfinite(amps)
            or amps < 0
            or type(row.get("refs")) is not list
            or not row["refs"]
        ):
            raise ValueError("explicit_finite_terminal_branch_current_required")
        if amps == 0:
            continue
        cells = set(select(row))
        if not cells or cells.intersection(result):
            raise ValueError("missing_or_overlapping_weighted_branch_contacts")
        # Preserve the existing uniform boundary approximation WITHIN a
        # declared electrode bank, not between distinct operating branches.
        # This is no claim of equal physical contact currents/capacity.
        result.update({cell: amps / len(cells) for cell in cells})
        if contacts is not None:
            contacts.append((row, cells))
    if not math.isclose(sum(result.values()), total_A, rel_tol=1e-9, abs_tol=1e-9):
        raise ValueError("terminal_branch_currents_do_not_sum_to_net_current")
    return result


def bank_voltages(solution, contacts):
    """Report potentials relative to this net's solver datum, never supply voltage.

    Each bank injects uniformly over its distinct cells. Its arithmetic
    mean potential is therefore the current-weighted electrode potential.
    Use the same contact set for direct solves and restored field reductions.
    """
    indices = solution.get("node_of")
    if indices is None:
        wanted = {cell for side in contacts.values() for _, cells in side for cell in cells}
        indices = {
            key: i for i, node in enumerate(solution["nodes"]) if (key := tuple(node)) in wanted
        }
    voltage = solution["V"]
    observed = {}
    for side, rows in contacts.items():
        observed[side] = []
        for row, cells in rows:
            if not cells or not all(cell in indices for cell in cells):
                raise ValueError("thermal_terminal_voltage_contact_missing")
            values = [1000.0 * float(voltage[indices[cell]]) for cell in cells]
            if not all(math.isfinite(v) for v in values):
                raise ValueError("thermal_nonfinite_terminal_potential")
            observed[side].append(
                dict(
                    refs=row["refs"],
                    pad_uuids=sorted(row.get("pad_uuids", [])),
                    amps=row["amps"],
                    cell_count=len(values),
                    mean_mV=math.fsum(values) / len(values),
                    min_mV=min(values),
                    max_mV=max(values),
                )
            )
    return observed
