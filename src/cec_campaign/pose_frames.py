"""Read-only, exact courtyard-frame intent for ordinary typed pose editing.

A library footprint origin is not necessarily its body's centre. This helper
rotates about the native courtyard bounding-box centre, not a guessed origin or
physical centroid. It owns no copper, clearance, assembly or release authority.
"""
from __future__ import annotations

import math

from . import geometry
from .identity import require
from .native import _native


def _bounds(footprint):
    court = footprint.GetCourtyard(footprint.GetLayer())
    require(court.OutlineCount() > 0, 'native_placement_face_courtyard_required')
    bounds = court.BBox()
    return [bounds.GetLeft(), bounds.GetTop(), bounds.GetRight(), bounds.GetBottom()]


def centred_rotation(board, footprint_uuid, *, quarter_turns, translation_nm=(0, 0)):
    """Return a standard ``poses`` intent without changing any Source item.

    Centre coordinates are carried doubled, so half-nanometre centres are not
    silently rounded. Refuse a requested pose whose native integer origin cannot
    preserve that frame exactly. An optional explicit translation is applied
    after rotation; it does not imply collision or outline clearance.
    """
    p, _quiet = _native()
    require(type(footprint_uuid) is str and bool(footprint_uuid),
            'explicit_native_footprint_uuid_required')
    require(type(quarter_turns) is int and -3 <= quarter_turns <= 3,
            'integer_quarter_turn_required')
    delta = geometry.point(list(translation_nm))
    selected = [fp for fp in board.GetFootprints()
                if str(fp.m_Uuid.AsString()) == footprint_uuid]
    require(len(selected) == 1, 'unique_actual_native_footprint_required')
    source = selected[0]
    angle = source.GetOrientationDegrees()
    require(math.isfinite(angle) and angle % 90 == 0,
            'cardinal_native_source_orientation_required')
    before = _bounds(source)
    centre2 = [before[0] + before[2], before[1] + before[3]]
    origin = list(source.GetPosition())
    offset2 = [2 * origin[i] - centre2[i] for i in (0, 1)]
    for _ in range(quarter_turns % 4):
        offset2 = [offset2[1], -offset2[0]]
    target2 = [centre2[i] + offset2[i] + 2 * delta[i] for i in (0, 1)]
    require(all(value % 2 == 0 for value in target2),
            'exact_courtyard_frame_requires_fractional_native_origin')
    target = geometry.point([value // 2 for value in target2])
    turn = (angle + 90 * quarter_turns) % 360
    if turn > 180:
        turn -= 360
    clone = p.Cast_to_FOOTPRINT(source.Duplicate(False))
    clone.SetOrientationDegrees(turn)
    clone.SetPosition(p.VECTOR2I(*target))
    after = _bounds(clone)
    require([after[0] + after[2], after[1] + after[3]] ==
            [centre2[i] + 2 * delta[i] for i in (0, 1)],
            'native_rotated_courtyard_frame_drift')
    require(list(source.GetPosition()) == origin and source.GetOrientationDegrees() == angle
            and _bounds(source) == before, 'source_pose_frame_mutated')
    return dict(operation=dict(kind='poses', poses=[dict(uuid=footprint_uuid,
                    at_nm=target, rotation_deg=turn)]),
                source_origin_nm=origin, source_courtyard_bounds_nm=before,
                source_courtyard_centre_twice_nm=centre2,
                candidate_courtyard_bounds_nm=after,
                frame='native placement-face courtyard bounding-box centre; not physical centroid',
                copper_ownership=False, clearance_checked=False,
                electrical_admission=False, release_authority=False)
