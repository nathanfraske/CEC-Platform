import copy
import pytest

from cec_campaign.current_incidence import project


def envelope(lo=0, hi=1):
    return dict(schema=1, variables=['x'], bounds_A={'x': [lo, hi]}, constraints=[])


def terminal(uid, comp, net, coef=0, offset=0, direction='bidirectional'):
    return dict(id=uid, component=comp, net=net, coefficients_A={'x': coef},
        offset_A=offset, allowed_direction=direction)


def loop():
    return [terminal('s+', 'source', 'P', -1), terminal('s-', 'source', 'G', 1),
        terminal('load+', 'load', 'P', 1), terminal('load-', 'load', 'G', -1)]


def test_ldo_input_output_ground_no_double_count():
    rows = [terminal('srcP','source','P',-1),terminal('srcG','source','G',1),
        terminal('in','ldo','P',1),terminal('out','ldo','O',-.5),
        terminal('ldoG','ldo','G',-.5),terminal('loadO','load','O',.5),
        terminal('loadG','load','G',-.5)]
    r=project(envelope(),rows)['vertices'][-1]
    assert r['terminal_currents_exact']['ldoG']=='-1/2'
    assert len(r['nets']['G']['sources'])==2
    assert r['nets']['G']['total_exact']=='1'


def test_tied_control_same_net_currents_remain_separate():
    rows=loop()+[terminal('controlIn','control','G',.2),
        terminal('controlOut','control','G',-.2)]
    r=project(envelope(),rows)['vertices'][-1]['nets']['G']
    assert {q['terminal_id'] for q in r['sources']}=={'load-','controlOut'}
    assert {q['terminal_id'] for q in r['sinks']}=={'s-','controlIn'}
    assert r['total_exact']=='6/5'


def test_signed_can_bus_only_cancels_when_supplied_relation_closes():
    rows=[terminal('VCC','CAN','P',1),terminal('H','CAN','H',-.3),
        terminal('L','CAN','L',.3),terminal('G','CAN','G',-1),
        terminal('Hterm','termination','H',.3),terminal('Lterm','termination','L',-.3),
        terminal('srcP','source','P',-1),terminal('srcG','source','G',1)]
    assert project(envelope(),rows)['consistent']
    bad=copy.deepcopy(rows);bad[2]['coefficients_A']['x']=.2
    with pytest.raises(ValueError,match='signed_component_current_not_conserved:CAN'):
        project(envelope(),bad)


def test_signed_can_common_mode_transfer_kept_with_explicit_external_return():
    rows=[terminal('VCC','CAN','P',1),terminal('H','CAN','H',-.3),
        terminal('L','CAN','L',.2),terminal('G','CAN','G',-.9),
        terminal('Hext','external','H',.3),terminal('Lext','external','L',-.2),
        terminal('Gext','external','G',-.1),terminal('srcP','source','P',-1),
        terminal('srcG','source','G',1)]
    r=project(envelope(),rows)['vertices'][-1]
    assert r['terminal_currents_exact']['G']=='-9/10'
    assert r['terminal_currents_exact']['Gext']=='-1/10'
    assert len(r['nets']['G']['sources'])==2


def test_direction_reversal_is_explicit_bidirectional_not_absolute_value():
    rows=[terminal('a','one','N',1,-.5),terminal('b','one','N',-1,.5)]
    vs=project(envelope(),rows)['vertices']
    assert vs[0]['nets']['N']['sources'][0]['terminal_id']=='a'
    assert vs[-1]['nets']['N']['sinks'][0]['terminal_id']=='a'


@pytest.mark.parametrize('rows',[[],{},[terminal('a','a','n')]*257])
def test_inventory_bound(rows):
    with pytest.raises(ValueError,match='bounded_explicit_current_terminal_inventory'):
        project(envelope(),rows)


def test_degenerate_constraint_affine_identity_not_global_polynomial_identity():
    rows=loop()
    rows[2]['coefficients_A']['x']=0;rows[2]['offset_A']=.25
    rows[3]['coefficients_A']['x']=0;rows[3]['offset_A']=-.25
    assert project(envelope(.25,.25),rows)['consistent']
    with pytest.raises(ValueError,match='signed_net_current_not_conserved'):
        project(envelope(.25,.5),rows)


def test_exact_tiny_unbalanced_is_not_tolerance_erased():
    rows=loop();rows[2]['offset_A']=1e-20;rows[3]['offset_A']=-1e-20
    with pytest.raises(ValueError,match='signed_net_current_not_conserved'):
        project(envelope(0,1e-20),rows)
    assert project(envelope(0,1e-20),loop())['vertices'][-1]['nets']['P']['total_exact']=='1/100000000000000000000'


@pytest.mark.parametrize('change,match',[
    (lambda r:r.append(copy.deepcopy(r[0])),'unique_current_terminal'),
    (lambda r:r[0].update(extra=True),'exact_current_terminal_schema'),
    (lambda r:r[0].update(offset_A=float('nan')),'finite'),
    (lambda r:r[0].update(offset_A=True),'numeric'),
    (lambda r:r[0].update(coefficients_A={'unknown':1}),'known_current_terminal'),
    (lambda r:r[0].update(allowed_direction='into_component'),'direction_violated'),
    (lambda r:r.pop(),'signed_component_current_not_conserved'),
])
def test_refuses_malformed_incomplete_or_wrong_direction(change,match):
    rows=loop();change(rows)
    with pytest.raises(ValueError,match=match):project(envelope(),rows)


def test_does_not_mutate_and_does_not_qualify_physical_inputs():
    e=envelope();rows=loop();before=copy.deepcopy((e,rows));r=project(e,rows)
    assert (e,rows)==before
    assert not r['native_identity_or_load_or_current_or_thermal_or_release_qualified']
    assert not r['missing_external_or_residual_or_split_terminals_invented']
    assert r['spatial_terminal_identity_preserved']
