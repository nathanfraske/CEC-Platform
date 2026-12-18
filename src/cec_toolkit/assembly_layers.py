"""Read-only, per-face review of nominal mask, visible ink and stencil apertures."""

from collections import Counter, defaultdict
import math

import shapely as sh
from shapely.ops import nearest_points

from .paths import sha


DEFAULT_WEB_MM = 0.20
CHORD_NM = 250
MAX_PAIRS = 500_000


def _id(item):
    return item.m_Uuid.AsString()


def _key(row):
    return row["owner_uuid"] or "", row["uuid"]


def _identity(item, owner):
    return dict(
        uuid=_id(item),
        owner_uuid=_id(owner) if owner else None,
        ref=owner.GetReference() if owner else None,
        kind=item.GetClass(),
        pad=item.GetNumber() if item.GetClass() == "PAD" else None,
        net=item.GetNetname() if hasattr(item, "GetNetname") else None,
    )


def _xy(p):
    return [round(p.x, 6), round(p.y, 6)]


def _shape(item, layer, margin=0):
    import pcbnew as k
    from cec_assembly_envelope import polygon_from_native

    poly = k.SHAPE_POLY_SET()
    if hasattr(item, "TransformTextToPolySet"):
        item.TransformTextToPolySet(poly, 0, CHORD_NM, k.ERROR_INSIDE)
        # Combine the overlapping strokes of each visible glyph.
        poly.Simplify()
    else:
        item.TransformShapeToPolygon(poly, layer, margin, CHORD_NM, k.ERROR_INSIDE)
        # A wide silkscreen arc can wrap its inner stroke past the arc center.
        # Union only that temporary stroke, never a saved fill or mask opening.
        if (
            layer in (k.F_SilkS, k.B_SilkS)
            and isinstance(item, k.PCB_SHAPE)
            and item.GetShape() == k.SHAPE_T_ARC
            and item.GetWidth() >= 2 * item.GetRadius() > 0
        ):
            poly.Simplify()
    # KiCad also emits annuli as a ring with a cut line to the hole.
    # Decode native holes on this temporary polygon before testing validity.
    from cec_fill_contours import rebuild
    geom = polygon_from_native(rebuild(poly))
    if geom.is_empty or not geom.is_valid or geom.area <= 0:
        raise ValueError("empty_or_invalid_native_shape")
    return geom


def _pairs(first, second, distance=0):
    """Bound the spatial join and refuse an unfinished inventory."""
    if not first or not second:
        return
    tree = sh.STRtree([shape for _, shape in second])
    count = 0
    for i, (_, shape) in enumerate(first):
        for j in sorted(tree.query(shape, predicate="dwithin", distance=distance)):
            if first is second and j <= i:
                continue
            count += 1
            if count > MAX_PAIRS:
                raise ValueError("assembly_pair_limit")
            yield i, int(j)


def _opening_groups(mask):
    # An intervening mask graphic or exposed via can connect two pads.
    # Treat point/edge contact separately from positive overlap.
    parents = list(range(len(mask)))

    def root(i):
        while parents[i] != i:
            parents[i] = parents[parents[i]]
            i = parents[i]
        return i

    for i, j in _pairs(mask, mask):
        if mask[i][1].intersection(mask[j][1]).area > 0:
            parents[root(j)] = root(i)
    clusters = defaultdict(list)
    for i in range(len(mask)):
        clusters[root(i)].append(i)
    for indices in clusters.values():
        pads = {_key(row): row for row, _ in (mask[i] for i in indices) if row["kind"] == "PAD"}
        if pads:
            yield list(pads.values()), sh.union_all([mask[i][1] for i in indices]), indices


def _face(board, side, threshold, findings, unresolved):
    import pcbnew as k

    cu, stop, stencil, silk = (
        (k.F_Cu, k.F_Mask, k.F_Paste, k.F_SilkS)
        if side == "F"
        else (k.B_Cu, k.B_Mask, k.B_Paste, k.B_SilkS)
    )
    mask, paste, ink, dnp_lands = [], [], [], []
    layers = {stop: mask, stencil: paste, silk: ink}
    footprints = sorted(board.GetFootprints(), key=_id)
    absent = {_id(fp) for fp in footprints if fp.IsDNP()}

    def issue(rule, layer, location, items, **details):
        items = sorted(items, key=_key)
        ids = {v for item in items for v in _key(item) if v}
        nets = sorted({q["net"] for q in items if q["net"]})
        names = sorted(
            {
                (item["ref"] or "board") + ("." + item["pad"] if item["pad"] else "")
                for item in items
            }
        )
        detail = ", ".join(names)
        if "width_mm" in details:
            detail += f" at {details['width_mm']:.4f} mm"
        findings.append(
            dict(
                type=rule,
                id=detail,
                layer=layer,
                at_mm=_xy(location),
                items=items,
                net=nets[0] if len(nets) == 1 else None,
                nets=nets,
                native_uuids=sorted(ids),
                **details,
            )
        )

    def collect(dst, item, owner, layer, margin=0):
        row = _identity(item, owner)
        try:
            shape = _shape(item, layer, margin)
        except (ValueError, RuntimeError, TypeError, sh.errors.GEOSException) as exc:
            target = stop if dst is mask else stencil if dst is paste else layer
            unresolved.append(
                dict(side=side, layer=board.GetLayerName(target), item=row, reason=str(exc))
            )
            # The layer declaration itself survives failed polygon conversion.
            if dst is paste and row["owner_uuid"] in absent:
                point = item.GetPosition()
                issue(
                    "dnp_paste",
                    side + ".Paste",
                    sh.Point(point.x / 1e6, point.y / 1e6),
                    [row],
                    basis="native_layer_unmeasured",
                    severity="blocking",
                )
            return
        if dst is mask:
            # Never join disjoint areas only because they share an object ID.
            for part in sh.get_parts(shape):
                dst.append((row, part))
        else:
            dst.append((row, shape))

    def drawing(item, owner=None):
        layer = item.GetLayer()
        if layer not in layers or (hasattr(item, "IsVisible") and not item.IsVisible()):
            return
        if hasattr(item, "GetShownText") and not item.GetShownText(False):
            return
        collect(layers[layer], item, owner, layer)

    for fp in footprints:
        for pad in sorted(fp.Pads(), key=_id):
            if pad.IsOnLayer(stop):
                collect(mask, pad, fp, cu, pad.GetSolderMaskExpansion(stop))
            if _id(fp) in absent and pad.IsOnLayer(cu) and pad.FlashLayer(cu):
                collect(dnp_lands, pad, fp, cu)
            if pad.IsOnLayer(stencil):
                offset = pad.GetSolderPasteMargin(stencil)
                if offset.x != offset.y:
                    # Keep a conservative candidate for an external overlap.
                    # Do not certify an anisotropically scaled aperture.
                    unresolved.append(
                        dict(
                            side=side,
                            item=_identity(pad, fp),
                            reason="anisotropic_paste_margin",
                            margin_nm=[offset.x, offset.y],
                        )
                    )
                collect(paste, pad, fp, cu, max(offset.x, offset.y))
        for item in [*fp.GraphicalItems(), *fp.GetFields()]:
            drawing(item, fp)
    for item in board.GetDrawings():
        drawing(item)
    for item in board.GetTracks():
        if item.IsOnLayer(stop):
            if isinstance(item, k.PCB_VIA) and item.IsTented(stop):
                continue
            collect(mask, item, None, cu, item.GetSolderMaskExpansion())
    for zone in board.Zones():
        if not zone.GetIsRuleArea() and any(zone.IsOnLayer(layer) for layer in layers):
            unresolved.append(
                dict(side=side, item=_identity(zone, None), reason="technical_layer_zone")
            )

    # Owned stencil graphics can overlap another part's paste even with
    # every part populated. Include drawn regions as well as pad apertures.
    paste.sort(key=lambda t: _key(t[0]))
    for i, j in _pairs(paste, paste):
        a, first = paste[i]
        b, second = paste[j]
        if not a["owner_uuid"] or not b["owner_uuid"] or a["owner_uuid"] == b["owner_uuid"]:
            continue
        common = first.intersection(second)
        if common.area > 0:
            issue(
                "cross_part_paste_overlap",
                side + ".Paste",
                common.representative_point(),
                [a, b],
                basis="aperture_intersection",
                area_mm2=common.area,
                overlap_bounds_mm=list(common.bounds),
                severity="blocking",
            )

    # DNP is independent of BOM exclusion. A stencil can also be drawn as
    # independent graphics or supplied by an adjacent footprint.
    declared = set()
    for row, shape in paste:
        if row["owner_uuid"] in absent and _key(row) not in declared:
            issue(
                "dnp_paste",
                side + ".Paste",
                shape.representative_point(),
                [row],
                basis="owned_aperture",
                severity="blocking",
            )
            declared.add(_key(row))
    for i, j in _pairs(dnp_lands, paste):
        pad, land = dnp_lands[i]
        other, aperture = paste[j]
        if pad["owner_uuid"] == other["owner_uuid"]:
            continue
        common = land.intersection(aperture)
        if common.area > 0:
            issue(
                "dnp_paste",
                side + ".Paste",
                common.representative_point(),
                [pad, other],
                basis="external_aperture_overlap",
                area_mm2=common.area,
                severity="blocking",
            )

    mask.sort(key=lambda t: _key(t[0]))
    groups = []
    for pads, shape, indices in _opening_groups(mask):
        groups.append((pads, shape))
        if len({q["owner_uuid"] for q in pads}) > 1:
            contributors = [mask[i][0] for i in indices]
            issue(
                "cross_part_mask_opening",
                side + ".Mask",
                shape.representative_point(),
                contributors,
                basis="positive_area_chain",
                severity="blocking",
            )
    for i, j in _pairs(groups, groups, threshold):
        a, first = groups[i]
        b, second = groups[j]
        if len({(q["owner_uuid"], q["pad"]) for q in a + b}) < 2:
            continue
        gap = first.distance(second)
        if 0 < gap and gap >= threshold - 1e-9:
            continue
        x, y = nearest_points(first, second)
        issue(
            "mask_openings_touch" if gap == 0 else "narrow_mask_web",
            side + ".Mask",
            x,
            a + b,
            width_mm=round(gap, 9),
            other_mm=_xy(y),
            review_mm=threshold,
        )
    for i, j in _pairs(ink, ink):
        a, first = ink[i]
        b, second = ink[j]
        if not a["owner_uuid"] or not b["owner_uuid"] or a["owner_uuid"] == b["owner_uuid"]:
            continue
        common = first.intersection(second)
        if common.area > 0:
            issue(
                "cross_part_silk_overlap",
                side + ".SilkS",
                common.representative_point(),
                [a, b],
                area_mm2=common.area,
            )
    for i, j in _pairs(ink, mask):
        mark, paint = ink[i]
        row, aperture = mask[j]
        if mark["owner_uuid"] and mark["owner_uuid"] == row["owner_uuid"]:
            continue
        common = paint.intersection(aperture)
        if common.area > 0:
            issue(
                "silk_over_other_mask",
                side + ".SilkS",
                common.representative_point(),
                [mark, row],
                mask_uuid=row["uuid"],
                ink_uuid=mark["uuid"],
                area_mm2=common.area,
            )
    return dict(
        mask_parts=len(mask),
        pad_openings=len(groups),
        visible_ink_parts=len(ink),
        paste_parts=len(paste),
        dnp_lands=len(dnp_lands),
        native_dnp_refs=sorted(fp.GetReference() for fp in footprints if _id(fp) in absent),
    )


def audit(path, *, mask_web_review_mm=DEFAULT_WEB_MM):
    import pcbnew as k
    from cec_swig_guard import pin

    if (
        type(mask_web_review_mm) not in (float, int)
        or not math.isfinite(mask_web_review_mm)
        or mask_web_review_mm < 0
    ):
        raise ValueError("mask_web_review_mm requires a nonnegative number")
    pin()
    before = sha(path)
    board = k.LoadBoard(str(path))
    if board is None:
        raise ValueError("Unable to load native board for assembly review")
    faces, findings, unresolved = {}, [], []
    for side in ("F", "B"):
        try:
            faces[side] = _face(board, side, mask_web_review_mm, findings, unresolved)
        except (
            ValueError,
            RuntimeError,
            TypeError,
            AttributeError,
            sh.errors.GEOSException,
        ) as exc:
            unresolved.append(dict(side=side, reason=str(exc)))
    if sha(path) != before:
        raise ValueError("Board changed during assembly layer review")
    findings.sort(key=lambda r: (r["layer"], r["type"], r["native_uuids"], r["at_mm"]))
    return dict(
        board_sha256=before,
        complete=not unresolved,
        findings=findings,
        faces=faces,
        unresolved=unresolved,
        release_authority=False,
        mask_web_review_mm=mask_web_review_mm,
        chord_error_nm=CHORD_NM,
        board_mask_min_web_mm=board.GetDesignSettings().m_SolderMaskMinWidth / 1e6,
        summary=dict(
            complete=not unresolved,
            findings=len(findings),
            by_rule=dict(Counter(r["type"] for r in findings)),
            unresolved=len(unresolved),
            review_required=bool(findings or unresolved),
        ),
        scope="Nominal native openings before plot web merging or silk clipping. Verify final mask and stencil films, population variant and fabricator capabilities.",
    )
