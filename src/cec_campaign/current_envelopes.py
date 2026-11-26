"""Exact vertices of small, explicitly bounded engineering current envelopes.

This numeric tool does not derive operating loads from conductor ratings. The
caller owns the source-backed constraints and physical mode/return boundaries.
Vertices suffice for maxima of convex functions of these current coordinates
only while the physical model remains fixed. No convexity or safe temperature
is inferred here, and no unfinished board construction is blocked by this tool.
"""
from __future__ import annotations

from fractions import Fraction
import hashlib
import itertools
import json
import math


def _number(value):
    if type(value) not in (int,float):
        raise ValueError('finite_numeric_current_envelope_value_required')
    try:
        if not math.isfinite(value) or abs(value)>1e9:
            raise ValueError('bounded_finite_current_envelope_value_required')
    except OverflowError as exc:
        raise ValueError('bounded_finite_current_envelope_value_required') from exc
    # Exact decimal value supplied by the caller, not a physical tolerance bound.
    result=Fraction(str(value))
    if max(result.numerator.bit_length(),result.denominator.bit_length())>128:
        raise ValueError('bounded_current_envelope_decimal_precision_required')
    return result


def _intersection(rows,limits):
    """Small exact Gauss-Jordan solve; singular active sets are not vertices."""
    n=len(rows)
    matrix=[list(row)+[limit] for row,limit in zip(rows,limits)]
    for col in range(n):
        pivot=next((i for i in range(col,n) if matrix[i][col]),None)
        if pivot is None:return None
        matrix[col],matrix[pivot]=matrix[pivot],matrix[col]
        scale=matrix[col][col]
        matrix[col]=[v/scale for v in matrix[col]]
        for i in range(n):
            if i==col:continue
            scale=matrix[i][col]
            matrix[i]=[a-scale*b for a,b in zip(matrix[i],matrix[col])]
    return tuple(row[-1] for row in matrix)


def _compile(declaration):
    if (type(declaration) is not dict or set(declaration)!={'schema','variables','bounds_A','constraints'}
            or type(declaration['schema']) is not int or declaration['schema']!=1):
        raise ValueError('explicit_current_envelope_schema_required')
    names=declaration['variables']
    if (type(names) is not list or not 1<=len(names)<=4
            or any(type(name) is not str or not name or len(name)>128 for name in names)
            or len(names)!=len(set(names))):
        raise ValueError('bounded_unique_current_envelope_variables_required')
    bounds=declaration['bounds_A'];constraints=declaration['constraints'];n=len(names)
    if type(bounds) is not dict or set(bounds)!=set(names):
        raise ValueError('explicit_finite_current_envelope_box_required')
    if type(constraints) is not list or len(constraints)>16-2*n:
        raise ValueError('current_envelope_constraint_inventory_bound')
    rows=[];limits=[]
    for index,name in enumerate(names):
        interval=bounds[name]
        if type(interval) is not list or len(interval)!=2:
            raise ValueError('explicit_finite_current_envelope_box_required')
        lo,hi=map(_number,interval)
        if not 0<=lo<=hi:raise ValueError('nonnegative_ordered_current_envelope_box_required')
        unit=tuple(Fraction(int(i==index)) for i in range(n))
        rows.extend([unit,tuple(-v for v in unit)]);limits.extend([hi,-lo])
    seen=set()
    for item in constraints:
        if type(item) is not dict or set(item)!={'id','coefficients','upper_A'}:
            raise ValueError('explicit_current_envelope_halfspace_required')
        name=item['id'];coefs=item['coefficients']
        if type(name) is not str or not name or len(name)>128 or name in seen:
            raise ValueError('unique_current_envelope_constraint_identity_required')
        seen.add(name)
        if type(coefs) is not dict or not set(coefs)<=set(names):
            raise ValueError('known_current_envelope_coefficient_variables_required')
        rows.append(tuple(_number(coefs.get(name,0)) for name in names))
        limits.append(_number(item['upper_A']))
    return names,rows,limits


def vertices(declaration):
    """Enumerate all vertices of the supplied bounded linear feasible region.

    Box bounds are mandatory: finding a few vertices must not falsely certify
    an unbounded region. Exact active-set solves avoid feasibility tolerances
    that can erase tiny corners or admit points outside a shared budget.
    Caller constraints are engineering data, not independently received facts.
    """
    names,rows,limits=_compile(declaration);n=len(names);points=set()
    active_sets=0
    for ids in itertools.combinations(range(len(rows)),n):
        active_sets+=1
        point=_intersection([rows[i] for i in ids],[limits[i] for i in ids])
        if point is not None and all(sum(a*x for a,x in zip(row,point))<=limit
                for row,limit in zip(rows,limits)):
            points.add(point)
    if not points:raise ValueError('infeasible_current_envelope')
    return dict(schema=1,variables=list(names),vertices_A=[[float(v) for v in p] for p in sorted(points)],
        vertices_exact=[[str(v) for v in p] for p in sorted(points)],
        constraint_sha256=hashlib.sha256(json.dumps(declaration,sort_keys=True,
            separators=(',',':'),allow_nan=False).encode()).hexdigest(),
        active_sets_checked=active_sets,finite_box_required=True,
        exact_for_supplied_decimal_coefficients=True,physical_input_uncertainty_qualified=False,
        scope='vertices_of_supplied_linear_current_envelope_not_operating_scenario_admission',
        fixed_physical_model_and_convex_objective_required_for_vertex_extrema=True,
        component_demand_or_thermal_or_release_qualified=False,construction_allowed=True)


def support(declaration,coefficients):
    """Exact maximum of one explicit linear form over the supplied envelope."""
    result=vertices(declaration);names=result['variables']
    if type(coefficients) is not dict or not set(coefficients)<=set(names):
        raise ValueError('known_current_envelope_coefficient_variables_required')
    coefs=[_number(coefficients.get(name,0)) for name in names]
    points=[tuple(map(Fraction,row)) for row in result['vertices_exact']]
    scores=[sum(a*x for a,x in zip(coefs,point)) for point in points]
    best=max(scores)
    return dict(maximum_A=float(best),maximum_exact=str(best),
        attaining_vertices_exact=[result['vertices_exact'][i] for i,value in enumerate(scores) if value==best],
        constraint_sha256=result['constraint_sha256'],
        component_demand_or_thermal_or_release_qualified=False)
