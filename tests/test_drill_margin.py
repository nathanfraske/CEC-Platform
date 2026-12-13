"""Exercise the geometry that a nominal KiCad design DRC can miss."""

import cec_swig_guard
import pcbnew as k
import pytest

from cec_drill_margin import audit, audit_board

cec_swig_guard.pin()


def board():
    b = k.CreateEmptyBoard()
    b.SetCopperLayerCount(4)
    for name in ('source', 'foreign'):
        b.Add(k.NETINFO_ITEM(b, name))
    return b


def via(b, x=10, y=10, *, net='source', remove_unused=False):
    v = k.PCB_VIA(b)
    v.SetViaType(k.VIATYPE_THROUGH)
    v.SetLayerPair(k.F_Cu, k.B_Cu)
    v.SetPosition(k.VECTOR2I_MM(x, y))
    v.SetWidth(k.FromMM(.45))
    v.SetDrill(k.FromMM(.20))
    v.SetNet(b.FindNet(net))
    if remove_unused:
        v.Padstack().SetUnconnectedLayerMode(k.UNCONNECTED_LAYER_MODE_REMOVE_EXCEPT_START_AND_END)
    b.Add(v)
    return v


def track(b, x, layer, *, net='foreign'):
    t = k.PCB_TRACK(b)
    t.SetStart(k.VECTOR2I_MM(x, 9))
    t.SetEnd(k.VECTOR2I_MM(x, 11))
    t.SetWidth(k.FromMM(.10))
    t.SetLayer(layer)
    t.SetNet(b.FindNet(net))
    b.Add(t)
    return t


def pad(b, x, y, *, slot=False, ref='P1'):
    fp = k.FOOTPRINT(b)
    fp.SetReference(ref)
    b.Add(fp)
    p = k.PAD(fp)
    p.SetPosition(k.VECTOR2I_MM(x, y))
    p.SetNumber('1')
    p.SetNet(b.FindNet('source'))
    if slot:
        p.SetAttribute(k.PAD_ATTRIB_PTH)
        p.SetShape(k.PAD_SHAPE_OVAL)
        p.SetSize(k.VECTOR2I_MM(1.2, 2.5))
        p.SetDrillShape(k.PAD_DRILL_SHAPE_OBLONG)
        p.SetDrillSize(k.VECTOR2I_MM(.6, 1.9))
        p.SetOrientationDegrees(90)
    else:
        p.SetAttribute(k.PAD_ATTRIB_SMD)
        p.SetLayerSet(p.SMDMask())
        p.SetShape(k.PAD_SHAPE_CIRCLE)
        p.SetSize(k.VECTOR2I_MM(.40, .40))
    fp.Add(p)
    return p


def get_pair(result, source, target, layer):
    return next(
        row for row in result['findings']
        if row['source']['uuid'] == source.m_Uuid.AsString()
        and row['target']['uuid'] == target.m_Uuid.AsString()
        and row.get('layer') == layer
    )


def test_same_bore_measures_each_foil_with_and_without_land():
    b = board()
    v = via(b, remove_unused=True)
    inner = track(b, 10.335, k.In1_Cu)
    outer = track(b, 10.350, k.F_Cu)
    track(b, 9.90, k.In2_Cu, net='source')
    result = audit_board(b)
    assert result['complete'], result['unsupported']
    row = get_pair(result, v, inner, b.GetLayerName(k.In1_Cu))
    assert row['gap_mm'] == pytest.approx(.185)
    assert row['status'] == 'below_floor'
    assert not row['drill_owner_land_flashed']
    row = get_pair(result, v, outer, 'F.Cu')
    assert row['gap_mm'] == pytest.approx(.200)
    assert row['nominal_via_land_to_target_mm'] == pytest.approx(.075)
    assert row['status'] == 'within_reserve'
    assert all(f['target'].get('net') != 'source' for f in result['findings'])


def test_rotated_slot_to_copper_uses_capsule_and_inner_pth_floor():
    b = board()
    owner = pad(b, 10, 10, slot=True)
    foreign = track(b, 11.25, k.In1_Cu)
    result = audit_board(b)
    assert result['complete'], result['unsupported']
    row = get_pair(result, owner, foreign, b.GetLayerName(k.In1_Cu))
    assert row['gap_mm'] == pytest.approx(.25)
    assert row['floor_mm'] == .30
    assert row['status'] == 'below_floor'
    assert row['source']['reference'] == 'P1'
    assert row['target']['net'] == foreign.GetNetname() == 'foreign'


def test_via_web_keeps_same_net_pairs():
    b = board()
    via(b)
    via(b, 10.399)
    result = audit_board(b)
    rows = [row for row in result['findings'] if row['check'] == 'drill_web']
    assert len(rows) == 1
    assert rows[0]['source']['net'] == rows[0]['target']['net'] == 'source'
    assert rows[0]['gap_mm'] == pytest.approx(.199)
    assert rows[0]['status'] == 'below_floor'


def test_curved_track_is_measured_from_its_swept_copper_edge():
    b = board()
    v = via(b, 10, 8.64)
    arc = k.PCB_ARC(b)
    arc.SetStart(k.VECTOR2I_MM(11, 10))
    arc.SetMid(k.VECTOR2I_MM(10, 9))
    arc.SetEnd(k.VECTOR2I_MM(9, 10))
    arc.SetWidth(k.FromMM(.10))
    arc.SetNet(b.FindNet('foreign'))
    arc.SetLayer(k.In1_Cu)
    b.Add(arc)
    row = get_pair(audit_board(b), v, arc, b.GetLayerName(k.In1_Cu))
    assert row['gap_mm'] == pytest.approx(.21, abs=55e-6)
    assert row['status'] == 'within_reserve'


def test_saved_zone_antipad_void_remains_open():
    b = board()
    v = via(b)
    layer = k.In1_Cu
    z = k.ZONE(b)
    z.SetLayer(layer)
    z.SetNet(b.FindNet('foreign'))
    b.Add(z)

    def square(lo, hi):
        chain = k.SHAPE_LINE_CHAIN()
        for x, y in ((lo, lo), (hi, lo), (hi, hi), (lo, hi)):
            chain.Append(k.VECTOR2I_MM(x, y))
        chain.SetClosed(True)
        return chain

    z.Outline().AddOutline(square(9, 11))
    filled = k.SHAPE_POLY_SET()
    filled.AddOutline(square(9, 11))
    filled.AddHole(square(9.71, 10.29), 0)
    z.SetFilledPolysList(layer, filled)
    z.SetIsFilled(True)
    z.SetNeedRefill(False)
    result = audit_board(b)
    assert result['complete'], result['unsupported']
    row = get_pair(result, v, z, b.GetLayerName(layer))
    assert row['gap_mm'] == pytest.approx(.190)
    assert row['status'] == 'below_floor'
    z.SetIsFilled(False)
    assert not audit_board(b)['complete']


def test_paste_land_requires_both_finish_flags_and_cli_snapshot_is_repeatable(tmp_path):
    b = board()
    settings = b.GetDesignSettings()
    settings.m_FillVias = settings.m_CapVias = True
    first = via(b)
    second = via(b, 11, 10)
    second.SetCappingMode(2)
    pad(b, 10, 10)
    pad(b, 11, 10, ref='P2')
    path = tmp_path / 'contact.kicad_pcb'
    assert k.SaveBoard(str(path), b)
    saved = path.read_bytes()
    result = audit(path)
    assert result['complete'], result['unsupported']
    assert result == audit(path)
    assert saved == path.read_bytes()
    result = {row['via']['uuid']: row for row in result['solder_land_hole_contacts']}
    assert result[first.m_Uuid.AsString()]['filled_and_capped']
    assert not result[second.m_Uuid.AsString()]['filled_and_capped']
