"""Analytic and adversarial finite-contact tests, not process qualification."""
import math
import time

import numpy as np
import pytest
import shapely
from shapely.geometry import LineString,Polygon,MultiPolygon,box
from shapely.ops import unary_union

import cec_conformal_copper as c


def ring(radius,n=32):
    return [(radius*math.cos(2*math.pi*i/n),radius*math.sin(2*math.pi*i/n)) for i in range(n)]


@pytest.mark.parametrize('h',[1.,.5,.25])
def test_hole_and_concave_domain_are_fully_meshed_without_hanging_edges(h):
    domain = box(0,0,4,4).difference(box(0,2,2,4)).difference(Polygon(
        [(2+.3*math.cos(t),1+.3*math.sin(t)) for t in np.linspace(0,2*math.pi,17)[:-1]]))
    m = c.mesh(domain,h)
    union = unary_union([Polygon(m['points'][t]) for t in m['triangles']])
    assert union.symmetric_difference(domain).area < 1e-12
    assert all(q in (1,2) for q in c.edge_counts(m['triangles']).values())
    assert m['receipt']['max_edge_mm'] <= h*(1+1e-12)


@pytest.mark.parametrize('h',[.5,.25])
def test_linear_rectangle_has_exact_resistance_and_energy(h):
    m = c.mesh(box(0,0,2,1),h)
    model = c.Model()
    ids = model.add_sheet('only',0,m,2.)
    src = ids[np.isclose(m['points'][:,0],0)]
    sink = ids[np.isclose(m['points'][:,0],2)]
    out = model.solve(src,sink,3.)
    assert out['resistance_ohm'] == pytest.approx(1.,rel=1e-11)
    assert out['joule_W'] == pytest.approx(9.,rel=1e-11)
    assert out['source_A'] == pytest.approx(3.)
    assert out['sink_A'] == pytest.approx(-3.)


@pytest.mark.parametrize('h',[.5,.25])
def test_radial_annuli_and_finite_barrel_match_analytic_series(h):
    inner,outer = ring(1),ring(2)
    domain = Polygon(outer,[inner])
    m = c.mesh(domain,h)
    model = c.Model()
    a = model.add_sheet('front',0,m,2.)
    b = model.add_sheet('back',1.6,m,3.)
    wall = LineString(inner+[inner[0]])
    receipt = model.add_wall('barrel',wall,[0,.3,1.1,1.6],4.)
    radial = np.linalg.norm(m['points'],axis=1)
    source = a[radial > 1.99]
    sink = b[radial > 1.99]
    out = model.solve(source,sink,1.)
    expected = math.log(2)/(2*math.pi*2)+1.6/(2*math.pi*4)+math.log(2)/(2*math.pi*3)
    assert out['resistance_ohm'] == pytest.approx(expected,rel=.035)
    assert receipt['positive_length_contact_edges'] > 1
    assert out['local_trace_constraints'] > 2
    assert not out['full_ring_or_cross_layer_ideal_ties']
    assert out['relative_energy_error'] < 1e-10
    assert sum(g['loss_W'] for g in out['groups']) == pytest.approx(out['joule_W'])
    assert all(g['loss_W'] > 0 for g in out['groups'])


def test_missing_wall_cannot_short_layers():
    m = c.mesh(box(0,0,1,1),.5)
    model = c.Model()
    a = model.add_sheet('front',0,m,1.)
    b = model.add_sheet('back',1,m,1.)
    with pytest.raises(c.Refusal,match='disconnected'):
        model.solve(a,b,1.)


def test_capsule_slot_uses_actual_finite_prism_perimeter_not_min_diameter():
    bore = LineString([(0,0),(1,0)]).buffer(.3,quad_segs=8)
    m = c.mesh(box(-1,-1,2,1).difference(bore),.5)
    model = c.Model()
    front = model.add_sheet('front',0,m,2.)
    back = model.add_sheet('back',1.6,m,3.)
    receipt = model.add_wall('slot',LineString(bore.exterior.coords),[0,.4,1.6],4.)
    out = model.solve(front,back,1.)
    assert receipt['perimeter_mm'] == pytest.approx(bore.length)
    assert out['resistance_ohm'] == pytest.approx(1.6/(bore.length*4),rel=1e-10)


def test_point_touching_distinct_polygons_are_not_perfect_electrical_short():
    m = c.mesh(MultiPolygon([box(0,0,1,1),box(1,1,2,2)]),.5)
    model = c.Model()
    ids = model.add_sheet('only',0,m,1.)
    with pytest.raises(c.Refusal,match='disconnected'):
        model.solve(ids[m['points'][:,0]<.1],ids[m['points'][:,0]>1.9],1.)


def test_computational_duplicate_vertices_do_not_create_ill_conditioned_fake_neck():
    domain = Polygon([(0,0),(1,0),(1,1),(1-1e-14,1),(0,1)])
    m = c.mesh(domain,.5)
    assert m['receipt']['component_and_hole_topology_preserved']
    assert m['receipt']['mesh_domain_area_difference_mm2'] < 1e-12
    model = c.Model()
    ids = model.add_sheet('only',0,m,1.)
    out = model.solve(ids[np.isclose(m['points'][:,0],0)],
                      ids[np.isclose(m['points'][:,0],1)],1.)
    assert out['resistance_ohm'] == pytest.approx(1.,rel=1e-10)


def test_actual_one_nm_gap_between_islands_is_not_numerical_duplicate():
    domain = MultiPolygon([box(0,0,1,1),box(1+1e-6,0,2,1)])
    m = c.mesh(domain,.5)
    model = c.Model()
    ids = model.add_sheet('only',0,m,1.)
    with pytest.raises(c.Refusal,match='disconnected'):
        model.solve(ids[m['points'][:,0]<.1],ids[m['points'][:,0]>1.9],1.)


@pytest.mark.parametrize('hole',[False,True])
def test_actual_one_nm_slit_or_void_survives_computational_cleanup(hole):
    cut = box(1,1 if hole else 0,1+1e-6,2)
    original = box(0,0,3,3).difference(cut)
    m = c.mesh(original,.5)
    represented = unary_union([Polygon(m['points'][t]) for t in m['triangles']])
    assert represented.intersection(cut).area < 1e-12
    assert represented.symmetric_difference(original).area < 1e-10
    assert len(represented.interiors) == int(hole)


def test_no_nearest_contact_to_antipad_or_touching_point():
    m = c.mesh(box(1.01,0,2,1),.5)
    model = c.Model()
    model.add_sheet('foreign',0,m,1.)
    boundary = LineString([(0,0),(1,0),(1,1),(0,1),(0,0)])
    with pytest.raises(c.Refusal,match='no_proven_positive_length'):
        model.add_wall('barrel',boundary,[0,1],1.)


def test_expired_deadline_is_not_reset():
    with pytest.raises(c.Refusal,match='deadline'):
        c.mesh(box(0,0,1,1),.2,deadline=time.monotonic()-1)
