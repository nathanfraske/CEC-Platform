"""Synthetic renamed envelopes, exact tiny corners, and independent LP replays."""
from copy import deepcopy
from fractions import Fraction
import itertools
import numpy as np
import pytest
from scipy.optimize import linprog
from cec_campaign import current_envelopes as envelopes


def declaration(names=('CAN','LDO','OUTPUT')):
    a,b,c=names
    return dict(schema=1,variables=list(names),bounds_A={a:[0,.07],b:[0,.5],c:[0,.2048376]},
        constraints=[dict(id='shared_input',coefficients={a:1,b:1},upper_A=.5),
            dict(id='nonnegative_internal_ground',coefficients={c:1,b:-1},upper_A=0)])


@pytest.mark.parametrize('names',[('CAN','LDO','OUTPUT'),('arbitrary_a','arbitrary_b','arbitrary_c')])
def test_same_shared_budget_not_duplicated_and_every_linear_support_matches_independent_lp(names):
    model=declaration(names);before=deepcopy(model)
    observed=envelopes.vertices(model);v=np.array(observed['vertices_A'])
    assert len(v)==8
    assert observed['finite_box_required'] and observed['construction_allowed']
    assert not observed['component_demand_or_thermal_or_release_qualified']
    for objective in itertools.product([-1,0,1],repeat=3):
        if not any(objective):continue
        result=linprog(-np.array(objective,dtype=float),A_ub=[[1,1,0],[0,-1,1]],b_ub=[.5,0],
            bounds=[(0,.07),(0,.5),(0,.2048376)],method='highs')
        assert result.success
        support=envelopes.support(model,dict(zip(names,objective)))
        assert support['maximum_A']==pytest.approx(-result.fun,abs=1e-12)
    assert envelopes.support(model,{names[0]:1,names[1]:1})['maximum_exact']=='1/2'
    assert model==before


def test_tiny_distinct_corner_not_merged_or_waived_by_float_tolerance():
    model=dict(schema=1,variables=['x','y'],bounds_A={'x':[0,1.],'y':[0,1.]},constraints=[
        dict(id='tiny_cut',coefficients={'x':1,'y':1},upper_A=1.999999999999)])
    observed=envelopes.vertices(model)
    points=[tuple(map(Fraction,row)) for row in observed['vertices_exact']]
    assert len(points)==5
    assert (Fraction(1),Fraction(1)) not in points
    assert max(sum(p) for p in points)==Fraction('1.999999999999')


def test_degenerate_fixed_dimension_still_has_complete_exact_vertices():
    model=dict(schema=1,variables=['a','b'],bounds_A={'a':[.2,.2],'b':[0,1]},constraints=[])
    assert envelopes.vertices(model)['vertices_exact']==[['1/5','0'],['1/5','1']]


@pytest.mark.parametrize('mutation',[
    lambda m:m.__setitem__('schema',True),
    lambda m:m['bounds_A'].pop('CAN'),
    lambda m:m['bounds_A'].__setitem__('CAN',[0,float('inf')]),
    lambda m:m['bounds_A'].__setitem__('CAN',[True,.07]),
    lambda m:m['bounds_A'].__setitem__('CAN',[-1,.07]),
    lambda m:m['bounds_A'].__setitem__('CAN',[1.,0.]),
    lambda m:m['constraints'][0]['coefficients'].__setitem__('not_native',1),
    lambda m:m['constraints'][0].__setitem__('upper_A',float('nan')),
    lambda m:m.__setitem__('variables',['CAN','CAN','OUTPUT']),
    lambda m:m['constraints'].append(deepcopy(m['constraints'][0])),
    lambda m:m['constraints'][0].__setitem__('upper_A',-1),
])
def test_unknown_nonfinite_unbounded_duplicate_and_infeasible_declarations_refuse(mutation):
    model=declaration();mutation(model)
    with pytest.raises(ValueError):envelopes.vertices(model)


def test_observations_do_not_alias_caller_constraints():
    model=declaration();before=deepcopy(model);result=envelopes.vertices(model)
    result['variables'][0]='mutated';result['vertices_A'][0][0]=55
    assert model==before
