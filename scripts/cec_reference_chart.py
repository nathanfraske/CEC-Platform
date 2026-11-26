"""Explicit agent-authored reference charts, not a placement or release gate.

The agent chooses the group, affine placement, label seats and any leaders.
This constructor checks actual native ink, mask openings, bores and material.
Real Reference fields remain visible; guides are owner children, not locks.
A source-bound receipt detects later edits and requests a chart refresh without
preventing those edits. No legacy solver, job scheduler or grading imports.
"""
import hashlib
import math

from cec_projected_reference_layout import _body
from cec_reference_layout import _mask_openings, _polygon, _stamp, _state


def _uid(item):
    return item.m_Uuid.AsString()


def _pose(fp):
    return dict(at_nm=list(fp.GetPosition()), angle_deg=fp.GetOrientationDegrees(),
                flipped=fp.IsFlipped(), footprint_id=str(fp.GetFPID().GetLibNickname()) + ':'
                + str(fp.GetFPID().GetLibItemName()))


def _line_state(item):
    return dict(start_nm=list(item.GetStart()), end_nm=list(item.GetEnd()),
                width_nm=item.GetWidth(), layer=item.GetLayer(),
                shape=int(item.GetShape()), filled=item.IsAnyFill())


def _ink_pin(item, layer):
    return hashlib.sha256(_polygon(item, layer).normalize().wkb).hexdigest()


def _xy(value):
    if (not isinstance(value, (list, tuple)) or len(value) != 2
            or any(type(v) not in (int, float) or not math.isfinite(v) for v in value)):
        raise ValueError('finite_explicit_chart_coordinate_required')
    return [round(v * 1e6) / 1e6 for v in value]


def compose_chart(board, owners, *, chart_id, source_origin_mm, target_origin_mm,
                  scale, caption_at_mm, face='B.Silkscreen', quarter_turns=0,
                  height_mm=1., stroke_mm=.15, clearance_mm=.15, edge_mm=.2,
                  source_path=None, board_hint=None):
    """Atomically construct one declared, uniformly scaled source-pattern map.

    owners: [{owner_uuid, label_at_mm, label_quarter_turns=0,
              leader_xy_mm=None}]. Labels may be inside the scaled body, or
    outside with an explicit leader from its boundary to the label's clearance
    envelope. No labels are invented, shortened, hidden or made smaller.
    No geometric search is performed. A refused chart leaves the board exact.
    """
    import pcbnew as p
    import cec_assembly_envelope as envelope
    import cec_board_geometry as geometry
    from shapely import affinity
    from shapely.geometry import LineString, Point
    from shapely.ops import unary_union

    values = (scale, height_mm, stroke_mm, clearance_mm, edge_mm)
    if (any(type(v) not in (int, float) or not math.isfinite(v) or v <= 0 for v in values)
            or not 1 <= scale <= 12 or height_mm < 1 or stroke_mm < .15
            or type(quarter_turns) is not int or not 0 <= quarter_turns < 4
            or not isinstance(chart_id, str) or not chart_id.isascii()
            or not chart_id or len(chart_id) > 24
            or any(not (q.isalnum() or q in '-_') for q in chart_id)
            or face not in ('F.Silkscreen', 'B.Silkscreen')):
        raise ValueError('bounded_explicit_readable_chart_parameters_required')
    owners = list(owners)
    if not 1 <= len(owners) <= 32 or any(not isinstance(q, dict) for q in owners):
        raise ValueError('one_to_32_explicit_chart_owners_required')
    keys = [q.get('owner_uuid') for q in owners]
    fps = {_uid(q): q for q in board.GetFootprints()}
    if (any(not isinstance(q, str) for q in keys) or len(keys) != len(set(keys))
            or not set(keys) <= set(fps) or len(fps) > 2048):
        raise ValueError('unique_exact_native_chart_owner_UUIDs_required')
    origin, target, caption_at = map(_xy, (source_origin_mm, target_origin_mm, caption_at_mm))
    layer = p.B_SilkS if face == 'B.Silkscreen' else p.F_SilkS
    cu = p.B_Cu if layer == p.B_SilkS else p.F_Cu
    grouped = {_uid(q) for group in board.Groups() for q in group.GetItems()}
    originals = {}
    for row in owners:
        fp = fps[row['owner_uuid']]
        field = fp.Reference()
        if (fp.GetLayer() == cu or field.IsLocked() or _uid(field) in grouped
                or field.GetFont() is not None or not field.IsVisible()
                or field.GetLayer() not in (p.F_SilkS, p.B_SilkS)
                or type(row.get('label_quarter_turns', 0)) is not int
                or not 0 <= row.get('label_quarter_turns', 0) < 4):
            raise ValueError('visible_ungrouped_opposite_face_native_reference_required')
        originals[row['owner_uuid']] = (field.GetLayer(), _state(field),
                                       {_uid(q) for q in fp.GraphicalItems()})
        _xy(row.get('label_at_mm'))
        leader = row.get('leader_xy_mm')
        if leader is not None:
            if not isinstance(leader, (list, tuple)) or not 2 <= len(leader) <= 5:
                raise ValueError('bounded_explicit_chart_leader_required')
            for point in leader:
                _xy(point)
    material = envelope.polygon_from_native(geometry.outline_material(board))
    usable = material.buffer(-edge_mm - .003, join_style=2)
    selected_fields = {_uid(fps[key].Reference()) for key in keys}
    fixed = []
    planar_source = None
    planar_authority = None
    planar_rows = []
    for item in [*board.GetDrawings(), *(q for fp in fps.values()
                 for q in [*fp.GraphicalItems(), *fp.GetFields()])]:
        if (item.GetLayer() == layer and _uid(item) not in selected_fields
                and (not hasattr(item, 'IsVisible') or item.IsVisible())):
            fixed.append(_polygon(item, layer))
    for fp in fps.values():
        if fp.GetLayer() == cu:
            court = fp.GetCourtyard(fp.GetLayer())
            if not court.OutlineCount():
                if source_path is None:
                    raise ValueError('same_face_body_reserve_unavailable')
                from cec_campaign import mechanical_policy, process_authority as process
                import cec_copper_echo as syntax
                if planar_source is None:
                    planar_source = process.pin(source_path)
                    planar_authority = mechanical_policy.context(source_path, board_hint)
                    saved = p.LoadBoard(str(source_path))
                    source_owners = {_uid(q): q for q in saved.GetFootprints()}
                original = source_owners.get(_uid(fp))
                def native_node(item):
                    io = p.PCB_IO_KICAD_SEXPR()
                    io.Format(item)
                    return syntax._parse(syntax._TOKEN.findall(io.GetStringOutput(False)))
                if original is None or not mechanical_policy.exact_planar(
                        original, fp, native_node(original), native_node(fp), planar_authority):
                    raise ValueError('same_face_body_reserve_unavailable')
                planar_rows.append(dict(owner_uuid=_uid(fp), reference=fp.GetReference(),
                    unchanged_source_declared_native_planar=True,
                    no_pads_or_3D_models=True, actual_mask_and_ink_still_reserved=True))
                continue
            fixed.append(envelope.polygon_from_native(court))
    mask = unary_union(_mask_openings(board, layer))
    obstacles = unary_union([*fixed, mask])
    guard = clearance_mm + .003
    width = round(stroke_mm * 1e6)
    planned, pending = [], []
    caption = p.PCB_TEXT(board)
    caption.SetText(f'{chart_id} FRONT REF MAP {scale:g}x' if cu == p.B_Cu
                    else f'{chart_id} BACK REF MAP {scale:g}x')
    caption_style = dict(at_nm=[round(q * 1e6) for q in caption_at], angle_deg=0,
                         size_nm=[round(height_mm * 1e6)] * 2, stroke_nm=width,
                         mirrored=layer == p.B_SilkS, visible=True,
                         hjust=int(p.GR_TEXT_H_ALIGN_CENTER), vjust=int(p.GR_TEXT_V_ALIGN_CENTER))
    caption.SetLayer(layer)
    _stamp(caption, caption_style)
    added_caption = False
    try:
        for row in owners:
            fp = fps[row['owner_uuid']]
            field = fp.Reference()
            body, basis = _body(fp)
            chart = affinity.translate(body, -origin[0], -origin[1])
            chart = affinity.scale(chart, xfact=scale, yfact=scale, origin=(0, 0))
            chart = affinity.rotate(chart, quarter_turns * 90, origin=(0, 0))
            chart = affinity.translate(chart, *target)
            # A diagram body surrounding an unrelated real pad/hole or label
            # is printable but misleading. Reserve its interior as well as
            # its ink; translated charts are not physical back projections.
            if chart.buffer(stroke_mm / 2).distance(obstacles) < guard:
                raise ValueError('chart_body_encloses_or_touches_existing_feature:' + fp.GetReference())
            # Construct and screen quantized native strokes, not a floating
            # outline that might differ from the saved geometry.
            lines = []
            for a, z in zip(chart.exterior.coords, list(chart.exterior.coords)[1:]):
                line = p.PCB_SHAPE(fp)
                line.SetShape(p.SHAPE_T_SEGMENT)
                line.SetLayer(layer)
                line.SetStart(p.VECTOR2I(*[round(v * 1e6) for v in a]))
                line.SetEnd(p.VECTOR2I(*[round(v * 1e6) for v in z]))
                line.SetWidth(width)
                if tuple(line.GetStart()) == tuple(line.GetEnd()):
                    raise ValueError('native_quantization_collapsed_chart_boundary')
                lines.append(line)
            outlines = unary_union([_polygon(q, layer) for q in lines])
            label = _xy(row['label_at_mm'])
            style = dict(caption_style, at_nm=[round(q * 1e6) for q in label],
                         angle_deg=90 * row.get('label_quarter_turns', 0))
            field.SetLayer(layer)
            _stamp(field, style)
            glyph = _polygon(field, layer)
            if outlines.distance(glyph) < guard:
                raise ValueError('chart_label_touches_body_guide')
            leader = row.get('leader_xy_mm')
            leader_points = None if leader is None else [_xy(q) for q in leader]
            if chart.buffer(-(stroke_mm / 2 + guard), join_style=2).covers(glyph):
                if leader is not None:
                    raise ValueError('inside_chart_label_does_not_need_leader')
            else:
                if leader is None:
                    raise ValueError('outside_chart_label_requires_explicit_leader')
                path = LineString(leader_points)
                end = glyph.envelope.buffer(guard + stroke_mm / 2, join_style=2)
                if (not path.is_simple or path.length <= 0
                        or Point(leader_points[0]).distance(chart.boundary) > .000002
                        or Point(leader_points[-1]).distance(end.boundary) > .000002
                        or path.intersection(chart.buffer(-.000002)).length > .000002):
                    raise ValueError('unambiguous_chart_body_to_label_leader_required')
                for a, z in zip(leader_points, leader_points[1:]):
                    line = p.PCB_SHAPE(fp)
                    line.SetShape(p.SHAPE_T_SEGMENT)
                    line.SetLayer(layer)
                    line.SetStart(p.VECTOR2I(*[round(v * 1e6) for v in a]))
                    line.SetEnd(p.VECTOR2I(*[round(v * 1e6) for v in z]))
                    line.SetWidth(width)
                    if tuple(line.GetStart()) == tuple(line.GetEnd()):
                        raise ValueError('collapsed_chart_leader_segment')
                    if _polygon(line, layer).distance(glyph) < clearance_mm:
                        raise ValueError('chart_leader_touches_label')
                    lines.append(line)
            ink = unary_union([glyph, *[_polygon(q, layer) for q in lines]])
            if (not usable.covers(ink) or ink.distance(obstacles) < guard
                    or any(ink.distance(q['ink']) < guard
                           or ink.distance(q['chart_body']) < guard
                           or chart.buffer(stroke_mm / 2).distance(q['ink']) < guard
                           for q in planned)):
                raise ValueError('declared_chart_ink_not_clear', dict(reference=fp.GetReference(),
                    bounds_mm=list(ink.bounds), inside_edge=usable.covers(ink),
                    mask_gap_mm=float(ink.distance(mask)),
                    other_ink_or_body_gap_mm=float(ink.distance(unary_union(fixed))),
                    peer_gaps_mm=[float(ink.distance(q['ink'])) for q in planned]))
            planned.append(dict(owner_uuid=_uid(fp), reference=fp.GetReference(),
                source_pose=_pose(fp), source_body_xy_mm=[list(q) for q in body.exterior.coords],
                projection_basis=basis, field_uuid=_uid(field), before_layer=originals[_uid(fp)][0],
                before=originals[_uid(fp)][1], after=style, guide_count=len(lines),
                actual_glyph_sha256=_ink_pin(field, layer),
                new_graphic_uuids=[_uid(q) for q in lines], leader_xy_mm=leader_points,
                graphic_states={_uid(q): _line_state(q) for q in lines},
                ink=ink, chart_body=chart.buffer(stroke_mm / 2)))
            pending.extend((fp, q) for q in lines)
        caption_ink = _polygon(caption, layer)
        if (not usable.covers(caption_ink) or caption_ink.distance(obstacles) < guard
                or any(caption_ink.distance(q['ink']) < guard for q in planned)):
            raise ValueError('chart_caption_not_clear')
        for fp, item in pending:
            fp.Add(item)
        board.Add(caption)
        added_caption = True
        if planar_source is not None:
            assert process.pin(source_path) == planar_source
            for stem in ('policy', 'contract'):
                authority = planar_authority['authority']
                if authority.get(stem + '_path'):
                    assert process._hash(authority[stem + '_path']) == authority[stem + '_sha256']
    except Exception:
        # Handles partially successful native Add(), including exceptions from
        # wrappers after the object was attached.
        for key, (old_layer, old_style, old_graphics) in originals.items():
            fp = fps[key]
            for item in list(fp.GraphicalItems()):
                if _uid(item) not in old_graphics:
                    fp.Remove(item)
            fp.Reference().SetLayer(old_layer)
            _stamp(fp.Reference(), old_style)
        if added_caption or any(_uid(q) == _uid(caption) for q in board.GetDrawings()):
            board.Remove(caption)
        raise
    for row in planned:
        row.pop('ink')
        row.pop('chart_body')
    return dict(schema=1, chart_id=chart_id, records=planned, face=face,
                source_origin_mm=origin, target_origin_mm=target, scale=scale,
                quarter_turns=quarter_turns, caption_uuid=_uid(caption),
                caption_text=caption.GetText(), caption_style=caption_style,
                caption_actual_glyph_sha256=_ink_pin(caption, layer),
                unchanged_source_planar_artwork=planar_rows,
                planar_source=planar_source,
                planar_authority=planar_authority['authority'] if planar_authority else None,
                references_visible=True, new_owner_locks=0, copper_and_poses_unchanged=True,
                chart_refresh_required_after_owned_source_or_owned_ink_edits=True,
                no_placement_admission_or_release_authority=True)


def chart_refresh_status(board, receipt):
    """Diagnose OWNED source/ink only; not a fresh context-clearance check.

    Unrelated edits can create new collisions: saved-native/factory checking
    remains necessary. This diagnostic never blocks or reverts source edits.
    """
    fps = {_uid(q): q for q in board.GetFootprints()}
    drawings = {_uid(q): q for q in board.GetDrawings()}
    reasons = []
    for row in receipt['records']:
        fp = fps.get(row['owner_uuid'])
        if fp is None:
            reasons.append(dict(owner_uuid=row['owner_uuid'], reason='owner_removed'))
            continue
        try:
            body, _ = _body(fp)
            matches = [list(q) for q in body.exterior.coords] == row['source_body_xy_mm']
        except ValueError:
            matches = False
        field = fp.Reference()
        items = {_uid(q): q for q in fp.GraphicalItems()}
        if (_pose(fp) != row['source_pose'] or not matches or fp.GetReference() != row['reference']
                or _uid(field) != row['field_uuid'] or _state(field) != row['after']
                or board.GetLayerName(field.GetLayer()) != receipt['face']
                or _ink_pin(field, field.GetLayer()) != row['actual_glyph_sha256']
                or not set(row['new_graphic_uuids']) <= items.keys()
                or any(_line_state(items[key]) != state for key, state in row['graphic_states'].items()
                       if key in items)):
            reasons.append(dict(owner_uuid=row['owner_uuid'], reason='source_or_chart_changed'))
    caption = drawings.get(receipt['caption_uuid'])
    if (caption is None or caption.GetText() != receipt['caption_text']
            or _state(caption) != receipt['caption_style']
            or _ink_pin(caption, caption.GetLayer()) != receipt['caption_actual_glyph_sha256']
            or board.GetLayerName(caption.GetLayer()) != receipt['face']):
        reasons.append(dict(reason='caption_changed_or_removed'))
    return dict(refresh_needed=bool(reasons), reasons=reasons,
                source_edits_blocked=False, clearance_context_revalidated=False,
                independent_fresh_saved_native_and_factory_check_required=True,
                release_authority=False)
