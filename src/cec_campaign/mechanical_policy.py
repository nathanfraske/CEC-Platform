"""Narrow Source-derived mechanical observations, never assembly admission.

Only a registered Source declaration can supply zero-height or edge intent.
The proofs below do not substitute for the actual edited mating/body checks.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from cec_pipeline.legacy import ROOT


def context(source, board_hint):
    import cec_board_policy as policy
    declaration = policy.load(str(source), board_hint=board_hint)
    params = declaration.get('params', {})
    selected = params.get('assembly_envelope', {})
    contract = ROOT / selected['contract'] if selected.get('contract') else None
    if contract is None:
        return dict(params=params, planar_footprints=set(), authority={})
    contents = contract.read_bytes()
    data = json.loads(contents)
    groups = data.get('envelope_groups', [])
    planar = set()
    counts = {}
    for row in groups:
        for name in row.get('footprints', []):
            counts[name] = counts.get(name, 0) + 1
            if (type(row.get('height_max_mm')) in (int, float)
                    and row['height_max_mm'] == 0 and row.get('basis') == 'native_planar'
                    and isinstance(row.get('evidence'), str) and row['evidence'].strip()):
                planar.add(name)
    planar = {name for name in planar if counts[name] == 1}
    path = declaration.get('source')
    return dict(params=params, planar_footprints=planar, authority=dict(
        policy_path=path, policy_sha256=hashlib.sha256(Path(path).read_bytes()).hexdigest() if path else None,
        contract_path=str(contract), contract_sha256=hashlib.sha256(contents).hexdigest(),
        actual_edited_mating_and_full_body_checks_independently_required=True))


def exact_planar(before, after, before_node, after_node, ctx):
    """A missing courtyard is not a body for an unchanged approved graphic."""
    import cec_copper_echo as syntax
    name = str(before.GetFPID().GetLibItemName())
    return (name in ctx['planar_footprints']
            and syntax._freeze(before_node) == syntax._freeze(after_node)
            and not list(before.Pads()) and not list(after.Pads())
            and not list(before.Models()) and not list(after.Models()))


def _outside(poly, outline):
    result = poly.CloneDropTriangulation()
    result.BooleanSubtract(outline)
    return result


def _points(poly):
    for n in range(poly.OutlineCount()):
        chain = poly.COutline(n)
        for i in range(chain.PointCount()):
            point = chain.CPoint(i)
            yield int(point.x), int(point.y)


def _one_outward_edge(exterior, outline):
    points = list(_points(outline))
    outside = list(_points(exterior))
    if not points or not outside:
        return None
    x0, x1 = min(x for x, y in points), max(x for x, y in points)
    y0, y1 = min(y for x, y in points), max(y for x, y in points)
    # Cardinal support planes are only a classifier. Exact native Boolean
    # identity below, not this bounding box, proves the translated exterior.
    sides = []
    for name, axis, boundary, sign in [('left', 0, x0, -1), ('right', 0, x1, 1),
                                      ('top', 1, y0, -1), ('bottom', 1, y1, 1)]:
        if (all(sign * (p[axis] - boundary) >= 0 for p in outside)
                and any(sign * (p[axis] - boundary) > 0 for p in outside)):
            sides.append((name, axis, boundary, sign))
    return sides[0] if len(sides) == 1 else None


def rigid_edge_overhang(before, after, before_node, after_node, old_outline, new_outline, ctx):
    """Exact tangential translation of an already permitted Source exterior.

    No rotation/flip, new exterior amplitude, copper outside, or inferred port
    role is accepted. An inconsistent selected edge remains a refusal.
    """
    import pcbnew
    params = ctx['params']
    ref = before.GetReference()
    if (params.get('connector_overhang') != 'edge'
            or params.get('anchor_roles', {}).get(ref) not in ('host', 'usb', 'power_in', 'power_out')
            or before.GetOrientationDegrees() % 360 != after.GetOrientationDegrees() % 360
            or before.IsFlipped() != after.IsFlipped()):
        return None
    # Native child records are footprint-local. Only the top-level origin may
    # differ; angle and face were checked independently above.
    import cec_copper_echo as syntax
    definition = lambda node: syntax._freeze([row for row in node
        if not (isinstance(row, list) and row and row[0] == 'at')])
    if definition(before_node) != definition(after_node):
        return None
    face = pcbnew.B_Cu if after.IsFlipped() else pcbnew.F_Cu
    a, b = before.GetCourtyard(face), after.GetCourtyard(face)
    if not a.OutlineCount() or not b.OutlineCount():
        return None
    old_out, new_out = _outside(a, old_outline), _outside(b, new_outline)
    edge = _one_outward_edge(old_out, old_outline)
    if edge is None or edge != _one_outward_edge(new_out, new_outline):
        return None
    if params.get('edge_override', {}).get(ref) != edge[0]:
        return None
    delta = after.GetPosition() - before.GetPosition()
    if (int(delta.x), int(delta.y))[edge[1]] != 0:
        return None
    translated = old_out.CloneDropTriangulation()
    translated.Move(delta)
    residual = _outside(new_out, translated)
    reverse = _outside(translated, new_out)
    if residual.OutlineCount() or reverse.OutlineCount():
        return None
    for pad in after.Pads():
        for layer in after.GetBoard().GetEnabledLayers().CuStack():
            if pad.IsOnLayer(layer):
                copper = pad.GetEffectivePolygon(layer)
                if not copper.OutlineCount() or _outside(copper, new_outline).OutlineCount():
                    return None
    return dict(reference=ref, edge=edge[0], translation_nm=[int(delta.x), int(delta.y)],
                exact_native_exterior_rigid_translation=True, normal_displacement_nm=0,
                outward_clearance_unchanged=True, all_actual_pad_copper_inside=True,
                complete_source_footprint_definition_unchanged=True,
                assembly_and_mating_qualified=False)


def co_moving_edge_overhang(before, after, before_node, after_node, old_outline, new_outline, ctx):
    """Inherit an exact declared exterior when its substrate edge co-moves.

    This is not permission for a new overhang or a connector role inference.
    Unlike the tangential proof above, a nonzero normal edge displacement is
    mandatory; its existing role gate is therefore not relaxed by this proof.
    """
    import pcbnew
    import cec_copper_echo as syntax

    params = ctx.get('params', {})
    ref = before.GetReference()
    selected = params.get('edge_override', {}).get(ref)
    if (params.get('connector_overhang') != 'edge'
            or selected not in ('left', 'right', 'top', 'bottom')
            or ref != after.GetReference()
            or before.GetOrientationDegrees() % 360 != after.GetOrientationDegrees() % 360
            or before.IsFlipped() != after.IsFlipped()):
        return None
    definition = lambda node: syntax._freeze([row for row in node
        if not (isinstance(row, list) and row and row[0] == 'at')])
    if definition(before_node) != definition(after_node):
        return None
    old_board, new_board = before.GetBoard(), after.GetBoard()
    if old_board is None or new_board is None:
        return None
    properties = lambda board: {str(k): str(v) for k, v in board.GetProperties().asdict().items()}
    old_props, new_props = properties(old_board), properties(new_board)
    if old_props.get('CEC_ASSEMBLY_POLICY') != new_props.get('CEC_ASSEMBLY_POLICY'):
        return None
    face = pcbnew.B_Cu if after.IsFlipped() else pcbnew.F_Cu
    a, b = before.GetCourtyard(face), after.GetCourtyard(face)
    if not a.OutlineCount() or not b.OutlineCount():
        return None
    old_out, new_out = _outside(a, old_outline), _outside(b, new_outline)
    old_edge = _one_outward_edge(old_out, old_outline)
    new_edge = _one_outward_edge(new_out, new_outline)
    if (old_edge is None or new_edge is None
            or old_edge[0] != selected or new_edge[0] != selected
            or (old_edge[1], old_edge[3]) != (new_edge[1], new_edge[3])):
        return None
    delta = after.GetPosition() - before.GetPosition()
    displacement = (int(delta.x), int(delta.y))
    normal = new_edge[2] - old_edge[2]
    if normal == 0 or displacement[old_edge[1]] != normal:
        return None
    translated = old_out.CloneDropTriangulation()
    translated.Move(delta)
    if (_outside(new_out, translated).OutlineCount()
            or _outside(translated, new_out).OutlineCount()):
        return None
    # A body-only polygon proof is insufficient. Require actual, nonempty
    # native pad copper on every applicable enabled layer in BOTH snapshots.
    for fp, outline in ((before, old_outline), (after, new_outline)):
        pads = list(fp.Pads())
        layers = list(fp.GetBoard().GetEnabledLayers().CuStack())
        if not pads or not layers:
            return None
        for pad in pads:
            observed = False
            for layer in layers:
                if not pad.IsOnLayer(layer):
                    continue
                observed = True
                copper = pad.GetEffectivePolygon(layer)
                if not copper.OutlineCount() or _outside(copper, outline).OutlineCount():
                    return None
            if not observed:
                return None
    return dict(reference=ref, edge=selected, translation_nm=list(displacement),
                normal_displacement_nm=normal, substrate_normal_displacement_nm=normal,
                source_edge_boundary_nm=old_edge[2], candidate_edge_boundary_nm=new_edge[2],
                exact_native_exterior_rigid_translation=True,
                exact_native_exterior_co_moving_edge=True,
                outward_clearance_unchanged=True, all_actual_pad_copper_inside=True,
                all_source_and_candidate_pad_copper_inside=True,
                complete_source_footprint_definition_unchanged=True,
                explicit_source_edge_override_required=True,
                inherited_source_overhang_only=True, assembly_and_mating_qualified=False)
