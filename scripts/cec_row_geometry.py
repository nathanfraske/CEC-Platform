"""Pure source-derived repeated-cell row pose algebra; no native writer."""
import math


def extend_row(placements, *, cells, moving_cell, row_cells, anchor_role,
               follower_owners=None, immutable_refs=(), side='before',
               tolerance_mm=.01):
    """Propose one whole-cell translation beside an existing uniform row.

    Already aligned cells and all unrelated poses remain untouched. Refuse
    ambiguous ownership, mismatched cell geometry and irregular rows instead
    of guessing a footprint/net map or silently normalizing other channels.
    """
    if (side not in ('before', 'after') or not 0 < tolerance_mm <= .1
            or not math.isfinite(tolerance_mm) or not 2 <= len(row_cells) <= 16
            or moving_cell in row_cells or len(set(row_cells)) != len(row_cells)):
        raise ValueError('bounded distinct repeated-cell row required')
    selected = [moving_cell, *row_cells]
    if any(name not in cells for name in selected):
        raise ValueError('declared cell missing')
    role_set = set(cells[moving_cell])
    if (not 2 <= len(role_set) <= 32 or anchor_role not in role_set
            or any(set(cells[name]) != role_set for name in selected)):
        raise ValueError('matching complete cell roles required')
    refs = [ref for name in selected for ref in cells[name].values()]
    if len(set(refs)) != len(refs) or any(ref not in placements for ref in refs):
        raise ValueError('unique live cell membership required')
    core_members = set(cells[moving_cell].values())
    members = set(core_members)
    followers = dict(follower_owners or {})
    for follower, owner in followers.items():
        if follower in refs or follower not in placements:
            raise ValueError('ambiguous or missing supply follower')
        if owner in core_members:
            members.add(follower)
    if len(members) > 64:
        raise ValueError('whole-cell member budget exceeded')
    for ref in set(refs) | members:
        pose = placements[ref]
        if len(pose) != 3 or not all(math.isfinite(float(v)) for v in pose):
            raise ValueError('finite XY/orientation poses required')
    reference = cells[row_cells[0]]
    reference_anchor = placements[reference[anchor_role]]
    for name in selected:
        cell = cells[name]
        anchor = placements[cell[anchor_role]]
        for role in role_set:
            a, b = placements[reference[role]], placements[cell[role]]
            if (math.dist((a[0]-reference_anchor[0], a[1]-reference_anchor[1]),
                          (b[0]-anchor[0], b[1]-anchor[1])) > tolerance_mm
                    or abs((float(a[2])-float(b[2])+180) % 360-180) > 1e-5):
                raise ValueError('cell geometry/orientation differs from row')
    anchors = [placements[cells[name][anchor_role]] for name in row_cells]
    pitch = tuple(anchors[1][axis]-anchors[0][axis] for axis in (0, 1))
    if math.hypot(*pitch) <= tolerance_mm:
        raise ValueError('nonzero repeated-cell pitch required')
    for a, b in zip(anchors, anchors[1:]):
        if math.dist(pitch, (b[0]-a[0], b[1]-a[1])) > tolerance_mm:
            raise ValueError('row is not uniformly spaced and collinear')
    end, sign = (anchors[0], -1) if side == 'before' else (anchors[-1], 1)
    target = tuple(end[axis]+sign*pitch[axis] for axis in (0, 1))
    origin = placements[cells[moving_cell][anchor_role]]
    delta = tuple(target[axis]-origin[axis] for axis in (0, 1))
    moved = math.hypot(*delta) > 1e-6
    if moved and members & set(immutable_refs):
        raise ValueError('whole cell intersects an immutable pose contract')
    poses = {ref: (placements[ref][0]+delta[0], placements[ref][1]+delta[1],
                   placements[ref][2]) for ref in sorted(members)}
    return dict(schema=1, kind='repeated-cell-row-extension', changed=moved,
        moving_cell=moving_cell, row_cells=list(row_cells), anchor_role=anchor_role,
        side=side, pitch_mm=list(pitch), delta_mm=list(delta), poses=poses,
        source_poses={ref: list(placements[ref]) for ref in sorted(members)},
        supply_followers=[dict(ref=ref, owner=followers[ref])
                          for ref in sorted(members & followers.keys())],
        routing_admitted=False, release_authority=False,
        requires_native_placement_and_incident_copper_revalidation=True)
