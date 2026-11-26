"""Current-conserving branch boundary conditions, not contact ampacity proof."""
import math


def branch_cells(branches, select, total_A):
    if type(branches) is not list or not branches:
        raise ValueError('explicit_nonempty_terminal_branches_required')
    result = {}
    for row in branches:
        amps = row.get('amps')
        if (type(amps) not in (int, float) or not math.isfinite(amps) or amps < 0
                or type(row.get('refs')) is not list or not row['refs']):
            raise ValueError('explicit_finite_terminal_branch_current_required')
        if amps == 0:
            continue
        cells = set(select(row))
        if not cells or cells.intersection(result):
            raise ValueError('missing_or_overlapping_weighted_branch_contacts')
        # Preserve the existing uniform boundary approximation WITHIN a
        # declared electrode bank, not between distinct operating branches.
        # This is no claim of equal physical contact currents/capacity.
        result.update({cell: amps / len(cells) for cell in cells})
    if not math.isclose(sum(result.values()), total_A, rel_tol=1e-9, abs_tol=1e-9):
        raise ValueError('terminal_branch_currents_do_not_sum_to_net_current')
    return result
