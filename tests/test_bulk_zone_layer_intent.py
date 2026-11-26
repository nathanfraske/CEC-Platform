"""Explicit private-zone placement on an enabled face grants no admission."""
import time

import pcbnew as p
import pytest
from cec_campaign import edit_ops


def source():
    board = p.CreateEmptyBoard()
    board.SetCopperLayerCount(4)
    net = p.NETINFO_ITEM(board, 'catalog-independent/supply')
    board.Add(net)
    zone = p.ZONE(board)
    zone.SetLayer(p.F_Cu)
    zone.SetNet(net)
    zone.SetLocalClearance(250000)
    zone.SetMinThickness(100000)
    zone.SetPadConnection(p.ZONE_CONNECTION_FULL)
    zone.SetAssignedPriority(3)
    zone.Outline().NewOutline()
    for point in [(0, 0), (1000000, 0), (1000000, 1000000), (0, 1000000)]:
        zone.Outline().Append(*point)
    board.Add(zone)
    return board, zone


def intent(template, layer):
    return dict(kind='zone', template_uuid=template.m_Uuid.AsString(), layer=layer,
                polygon_nm=[[5000000, 5000000], [7000000, 5000000],
                            [7000000, 7000000], [5000000, 7000000]], holes_nm=[])


@pytest.mark.parametrize('layer', ['F.Cu', 'In1.Cu', 'B.Cu'])
def test_new_zone_can_select_actual_enabled_face_without_mutating_source_template(layer):
    board, template = source()
    result = edit_ops.apply(board, [intent(template, layer)], identity='explicit-layer',
                            deadline=time.monotonic()+1.)
    assert len(result['operations']) == 1
    assert not result['operations'][0]['changed_uuids']
    child = next(z for z in board.Zones() if z.m_Uuid != template.m_Uuid)
    assert child.GetLayer() == board.GetLayerID(layer)
    assert template.GetLayer() == p.F_Cu
    for getter in ['GetNetname', 'GetLocalClearance', 'GetMinThickness',
                   'GetPadConnection', 'GetAssignedPriority']:
        assert getattr(child, getter)() == getattr(template, getter)()


@pytest.mark.parametrize('layer', ['In3.Cu', 'Edge.Cuts', 'not-a-layer', '', True, None, 1])
def test_disabled_or_noncopper_face_is_not_a_silent_zone_retarget(layer):
    board, template = source()
    with pytest.raises(ValueError, match='enabled_native_copper_zone_layer_required'):
        edit_ops.apply(board, [intent(template, layer)], identity='invalid-layer',
                       deadline=time.monotonic()+1.)
    assert len(list(board.Zones())) == 1


def test_multiface_template_is_not_silently_collapsed_by_layer_intent():
    board, template = source()
    layers = p.LSET()
    layers.AddLayer(p.F_Cu)
    layers.AddLayer(p.B_Cu)
    template.SetLayerSet(layers)
    with pytest.raises(ValueError, match='single_face_zone_template_required'):
        edit_ops.apply(board, [intent(template, 'In1.Cu')], identity='multiface',
                       deadline=time.monotonic()+1.)
    assert len(list(board.Zones())) == 1
    assert set(template.GetLayerSet().CuStack()) == {p.F_Cu, p.B_Cu}


def test_explicit_new_owner_name_priority_do_not_rewrite_template_process():
    board, template = source()
    op = intent(template, 'In1.Cu')
    op.update(name='Purposeful power corridor', priority=17)
    edit_ops.apply(board, [op], identity='new-owner', deadline=time.monotonic()+1.)
    child = next(z for z in board.Zones() if z.m_Uuid != template.m_Uuid)
    assert child.GetZoneName() == op['name'] and child.GetAssignedPriority() == 17
    assert template.GetZoneName() == '' and template.GetAssignedPriority() == 3
    assert child.GetLocalClearance() == template.GetLocalClearance()


@pytest.mark.parametrize('field,value', [
    ('name', ''), ('name', 'bad\nname'), ('name', 7), ('name', 'x'*257),
    ('priority', True), ('priority', -1), ('priority', 100001), ('priority', 3.0),
])
def test_invalid_zone_metadata_refuses_without_a_child(field, value):
    board, template = source()
    op = intent(template, 'In1.Cu')
    op[field] = value
    with pytest.raises(ValueError):
        edit_ops.apply(board, [op], identity='invalid-metadata', deadline=time.monotonic()+1.)
    assert len(list(board.Zones())) == 1
