"""Independent synthetic wall/trace tests; no native operating/process rating."""
import numpy as np
import pytest
from shapely.geometry import LineString, Polygon, box

import cec_conformal_copper as c


def accounting(out, amps=1):
    assert out['source_A'] == pytest.approx(amps)
    assert out['sink_A'] == pytest.approx(-amps)
    assert out['relative_free_dof_KCL'] < 1e-10
    assert out['relative_energy_error'] < 1e-10
    assert out['joule_W'] == pytest.approx(out['resistance_ohm'] * amps**2)
    assert out['joule_W'] == pytest.approx(out['terminal_work_W'])
    assert not out['full_ring_or_cross_layer_ideal_ties']


@pytest.mark.parametrize('reverse', [False, True])
def test_square_wall_full_axial_ring_has_exact_finite_R_and_no_seam_doublecount(reverse):
    bore = [(0, 0), (1, 0), (1, 1), (0, 1), (0, 0)]
    if reverse:
        bore = list(reversed(bore))
    wall = LineString(bore)
    mesh = c.mesh(box(-1, -1, 2, 2).difference(Polygon(bore)), .5)
    model = c.Model()
    a = model.add_sheet('front', 0, mesh, 3)
    b = model.add_sheet('back', 1.6, mesh, 4)
    receipt = model.add_wall('wall', wall, [0, .3, 1.1, 1.6], 2)
    # All sheet nodes are electrodes ONLY for this axial wall oracle.
    out = model.solve(a, b, 2)
    assert out['resistance_ohm'] == pytest.approx(1.6 / (4 * 2), rel=1e-11)
    assert all(g['loss_W'] < 1e-20 for g in out['groups'] if g['kind'] == 'sheet')
    assert receipt['attached_trace_nodes'] > 4
    accounting(out, 2)


@pytest.mark.parametrize('shift,reverse', [(0, False), (1, False), (2, True)])
def test_angular_wall_two_equal_free_arcs_in_parallel(shift, reverse):
    corners = [(0, 0), (1, 0), (1, 1), (0, 1)]
    corners = corners[shift:] + corners[:shift]
    if reverse:
        corners.reverse()
    model = c.Model()
    source, sink = [], []
    depths = [0, .25, .5, .75, 1]
    # Source/sink electrodes cover opposite side strips at every axial row.
    # Remaining two side strips are exact unit-length angular resistors.
    for i, z in enumerate(depths):
        sm = c.mesh(box(0, -.5, 1, 0), .5)
        tm = c.mesh(box(0, 1, 1, 1.5), .5)
        source.extend(model.add_sheet(('src', i), z, sm, 3))
        sink.extend(model.add_sheet(('snk', i), z, tm, 3))
    model.add_wall('wall', LineString(corners + [corners[0]]), depths, 2,
        max_axial_mm=.25)
    out = model.solve(source, sink, 1)
    # R_arc = length/(conductance*height)=1/2; two physical arcs parallel.
    assert out['resistance_ohm'] == pytest.approx(.25, rel=1e-11)
    accounting(out)


def staggered(*, include_wall=True, remove_contact=False, current=1):
    model = c.Model()
    bore = LineString([(0, 0), (1, 0), (1, 1), (0, 1), (0, 0)])
    left = c.mesh(box(-1, 0, 0, 1), .25)
    # Relocating the receiving sheet removes its positive-length wall contact.
    right = c.mesh(box(1.01 if remove_contact else 1, 0, 2, 1), .25)
    a = model.add_sheet('left', 0, left, 2)
    b = model.add_sheet('right', 1, right, 2)
    if include_wall:
        model.add_wall('wall', bore, [0, .5, 1], 1, max_axial_mm=.25)
    src = a[np.isclose(left['points'][:, 0], -1)]
    snk = b[np.isclose(right['points'][:, 0], 2)]
    return model, src, snk


def test_staggered_contacts_have_finite_angular_wall_and_quadratic_power():
    model, src, snk = staggered()
    first = model.solve(src, snk, 1)
    second = model.solve(src, snk, 2)
    accounting(first)
    accounting(second, 2)
    assert first['resistance_ohm'] > 0
    assert second['resistance_ohm'] == pytest.approx(first['resistance_ohm'])
    assert second['joule_W'] == pytest.approx(4 * first['joule_W'])
    wall = next(g for g in model.groups if g['kind'] == 'barrel')
    # s-gradient must be nonzero; an ideal ring would erase angular drop.
    assert np.max(np.abs(wall['gradient_V_per_mm'][:, 0])) > .01
    for weights in model.constraints.values():
        assert 1 <= len(weights) <= 2
        assert sum(weights.values()) == pytest.approx(1)
        assert len({model.nodes[node][1][0] for node in weights}) == 1


@pytest.mark.parametrize('include_wall,remove_contact', [(False, False), (True, True)])
def test_removing_wall_or_receiving_arc_refuses(include_wall, remove_contact):
    model, src, snk = staggered(include_wall=include_wall, remove_contact=remove_contact)
    with pytest.raises(c.Refusal, match='disconnected'):
        model.solve(src, snk, 1)


def test_point_contact_does_not_count_as_positive_arc():
    model = c.Model()
    model.add_sheet('point_only', 0, c.mesh(box(1, 1, 2, 2), .5), 1)
    with pytest.raises(c.Refusal, match='no_proven_positive_length'):
        model.add_wall('wall', LineString([(0,0),(1,0),(1,1),(0,1),(0,0)]), [0,1], 1)


def test_real_sheet_terminal_contract_rejects_unconstrained_barrel_node():
    model, src, snk = staggered()
    barrel = next(i for i, (kind, key) in enumerate(model.nodes)
        if kind == 'barrel' and i not in model.constraints)
    with pytest.raises(c.Refusal, match='real_unconstrained_sheet'):
        model.solve([barrel], snk, 1)


def test_nonmatching_layer_mesh_uses_local_linear_trace_not_ring_tie():
    ring = LineString([(0,0),(1,0),(1,1),(0,1),(0,0)])
    domain = box(-1,-1,2,2).difference(Polygon(ring))
    model = c.Model()
    front = c.mesh(domain, 1)
    back = c.mesh(domain, .25)
    a = model.add_sheet('coarse', 0, front, 2)
    b = model.add_sheet('fine', 1, back, 2)
    model.add_wall('wall', ring, [0,1], 1)
    interpolated = 0
    for slave, weights in model.constraints.items():
        kind, (_, s, z) = model.nodes[slave]
        assert kind == 'barrel'
        keys = [model.nodes[node][1] for node in weights]
        assert all(key[0] == ('coarse' if z == 0 else 'fine') for key in keys)
        assert len(weights) <= 2
        weighted_xy = sum(weight * np.asarray(model.nodes[node][1][1])
            for node, weight in weights.items())
        assert np.linalg.norm(weighted_xy - np.asarray(ring.interpolate(s).coords[0])) < 1e-10
        interpolated += len(weights) == 2
    assert interpolated > 0
    out = model.solve(a, b, 1)
    assert out['resistance_ohm'] == pytest.approx(1/4, rel=1e-11)
    accounting(out)


@pytest.mark.parametrize('epsilon', [1e-12, 4e-12])
@pytest.mark.parametrize('reverse', [False, True])
def test_periodic_wall_normalizes_subresolution_contact_at_closure(epsilon, reverse):
    """The cyclic seam needs the same duplicate handling as interior angles.

    These offsets are far below a native nm and the existing interface
    tolerance. A genuine 1 nm gap must not be merged by this regression.
    No sheet or barrel current/energy tolerance is widened.
    """
    def make(offset):
        corners = [(0, 0), (1, 0), (1, 1), (0, 1), (0, 0)]
        if reverse:
            corners.reverse()
        model = c.Model()
        front = c.mesh(box(-1, offset, 0, 1), .25)
        back = c.mesh(box(1, 0, 2, 1), .25)
        a = model.add_sheet('front', 0, front, 2)
        b = model.add_sheet('back', 1, back, 2)
        receipt = model.add_wall('wall', LineString(corners), [0, .5, 1], 1)
        wall = next(g for g in model.groups if g['kind'] == 'barrel')
        angular_intervals = np.ptp(wall['coordinates'][:, :, 0], axis=1)
        # Before the fix, the forward ring retains a 1e-12 mm closing cell.
        assert np.min(angular_intervals) > 1e-9
        src = a[np.isclose(front['points'][:, 0], -1)]
        snk = b[np.isclose(back['points'][:, 0], 2)]
        return model.solve(src, snk, 1), receipt
    reference, _ = make(0)
    out, receipt = make(epsilon)
    assert out['resistance_ohm'] == pytest.approx(reference['resistance_ohm'], rel=1e-10)
    assert receipt['periodic_seam_duplicates_merged'] == (0 if reverse else 1)
    assert receipt['periodic_seam_max_displacement_mm'] <= 1e-8
    accounting(out)
