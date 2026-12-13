import math

import pytest
from shapely.geometry import Polygon, box

from cec_toolkit.junction_repair import (
    Arm,
    biarc,
    fit_fork,
    included_angles,
    ray,
    scale,
    sub,
    unit,
)


def test_branch_opens_acute_pair_with_anchored_ends_and_equal_width_paths():
    # The plans use the real terminal approaches, including a straight stem.
    anchors = [(-1.5, 0.0), (1.4, -0.9), (1.45, 0.7)]
    approaches = [(-1.0, 0.0), unit((1.0, -0.3)), unit((1.0, 0.3))]
    arms = [
        Arm([], tip, direction, 0.15, math.hypot(*tip))
        for tip, direction in zip(anchors, approaches)
    ]
    origin = (0.0, 0.0)
    first_angle = min(included_angles([math.atan2(p[1], p[0]) for p in anchors]))
    assert first_angle < 60
    result = fit_fork(origin, arms, 105, 0.12, 0.75, box(-3, -3, 3, 3), [Polygon()] * 3, 0.6)
    assert result is not None
    _, root, angles, fit = result
    assert min(angles) >= 105
    for arm, (pieces, route, length_delta) in zip(arms, fit):
        assert pieces[0].start == root
        assert pieces[-1].end == arm.anchor
        assert route.is_simple
        assert abs(length_delta) <= 0.6
    assert any(piece.mid for pieces, _, _ in fit for piece in pieces)


def test_fixed_fork_rejects_a_clearance_conflict():
    angles = [math.radians(a) for a in (10, 40, 200)]
    arms = [Arm([], scale(ray(angle), 1), ray(angle), 0.15, 1.0) for angle in angles]
    barrier = box(-0.1, -0.1, 0.1, 0.1)
    assert fit_fork((0.0, 0.0), arms, 90, 0.12, 0.0, box(-2, -2, 2, 2), [barrier] * 3, 1.0) is None


def test_two_departures_can_open_at_a_fixed_native_landing():
    angles = [math.radians(a) for a in (-18, 25)]
    arms = [Arm([], scale(ray(angle), 1.7), ray(angle), 0.15, 1.7) for angle in angles]
    result = fit_fork((0.0, 0.0), arms, 90, 0.12, 0.0, box(-2, -2, 2, 2), [Polygon()] * 2, 0.6)
    assert result is not None
    assert result[1] == (0.0, 0.0)
    assert min(result[2]) >= 90 - 1e-8


def test_biarc_keeps_tangent_and_ends_for_both_directions():
    incoming = (1.0, 0.0)
    outgoing = unit((1.0, 0.55))
    a, b = (0.0, 0.0), (1.8, 0.9)
    first, second = biarc(a, b, incoming, outgoing, 0.1)
    reverse_first, reverse_second = biarc(b, a, scale(outgoing, -1), (-1.0, 0.0), 0.1)
    assert first.start == a
    assert second.end == b
    assert first.end == second.start
    assert reverse_first.end == pytest.approx(first.end)
    assert reverse_second.end == a
    assert math.hypot(*sub(second.end, b)) == 0.0


def test_trim_at_bend_matches_preserved_departure():
    import pcbnew as k
    from cec_toolkit.junction_repair import read_arm
    from cec_native_items import create_empty_board

    board = create_empty_board()
    origin = k.VECTOR2I(0, 0)
    corner = k.VECTOR2I(1_000_000, 0)
    tip = k.VECTOR2I(1_000_000, 1_000_000)
    first, retained = k.PCB_TRACK(board), k.PCB_TRACK(board)
    for track, start, end in [(first, origin, corner), (retained, corner, tip)]:
        track.SetStart(start)
        track.SetEnd(end)
        track.SetWidth(150_000)
        board.Add(track)
    graph = {(0, k.F_Cu, corner.x, corner.y): [(first, -1, 0), (retained, 0, 1)]}
    arm = read_arm(k, graph, (0, k.F_Cu, 0, 0), first, corner, 1.05, set())
    assert arm.original == [first] and arm.anchor == (1, 0)
    assert arm.tangent == (0, 1)
