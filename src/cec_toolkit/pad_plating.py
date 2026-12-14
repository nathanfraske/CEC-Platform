"""Compare SMD lands with plated holes, outer lands and local process openings."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
import math
from pathlib import Path

import shapely as sh

from .assembly_layers import _id, _shape, CHORD_NM
from .paths import sha
from .plating_geometry import Region, capsule, interception, measure, pad_shape

DEFAULT_REVIEW_MM = 0.20
MAX_PAIRS = 150_000
ERRORS = (ValueError, RuntimeError, TypeError, AttributeError, sh.errors.GEOSException)


@dataclass
class Surface:
    identity: dict
    copper: Region | None
    bore: Region | None = None
    mask: list = field(default_factory=list)
    paste: list = field(default_factory=list)

    def envelope(self):
        boxes = [r.bounds for r in (self.copper, self.bore) if r is not None]
        # A board-edge opening can be shared by many components. Attaching
        # its whole bounding rectangle to every bore makes unrelated pads
        # candidates across the board. Select by physical lands and their
        # own layer expansion. Measure local artwork on each selected pair.
        boxes.extend(
            r.bounds for meta, r in self.mask + self.paste if meta["basis"] == "native_layer"
        )
        return sh.box(*sh.total_bounds(boxes))


def _openings(board, k, layer, issues):
    """Index face-local artwork and mask/paste-only technical pads."""
    entries = []

    def add(item, owner=None):
        if not item.IsOnLayer(layer) or hasattr(item, "IsVisible") and not item.IsVisible():
            return
        try:
            if hasattr(item, "GetShownText") and not item.GetShownText(False):
                return
            expansion = 0
            if isinstance(item, k.PAD):
                if layer in (k.F_Mask, k.B_Mask):
                    expansion = item.GetSolderMaskExpansion(layer)
                else:
                    offset = item.GetSolderPasteMargin(layer)
                    if offset.x != offset.y:
                        raise ValueError("anisotropic_paste_margin")
                    expansion = offset.x
            shape = _shape(item, layer, expansion)
            for part in sh.get_parts(shape):
                entries.append(
                    (
                        dict(
                            uuid=_id(item),
                            owner_uuid=_id(owner) if owner else None,
                            basis="local_artwork",
                        ),
                        Region(part, error=CHORD_NM / 1e6),
                    )
                )
        except ERRORS as exc:
            issues.append(dict(uuid=_id(item), layer=board.GetLayerName(layer), reason=str(exc)))

    for zone in board.Zones():
        if zone.IsOnLayer(layer) and not zone.GetIsRuleArea():
            issues.append(
                dict(uuid=_id(zone), layer=board.GetLayerName(layer), reason="technical_layer_zone")
            )
    for drawing in board.GetDrawings():
        add(drawing)
    cu = k.F_Cu if layer in (k.F_Mask, k.F_Paste) else k.B_Cu
    for fp in board.GetFootprints():
        for drawing in [*fp.GraphicalItems(), *fp.GetFields()]:
            add(drawing, fp)
        for pad in fp.Pads():
            if not pad.IsOnLayer(cu) and not pad.HasHole():
                add(pad, fp)
    entries.sort(key=lambda pair: pair[0]["uuid"])
    tree = sh.STRtree([v.bounds for _, v in entries])

    def local(base):
        for i in sorted(tree.query(base.bounds)):
            identity, r = entries[i]
            if measure(base, r, 0)["gap_mm"] < 0:
                yield identity, r

    return local


def _add_layers(surface, item, k, cu, mask, paste, local_mask, local_paste, issues):
    base = surface.copper or surface.bore
    surface.mask.extend(local_mask(base))
    surface.paste.extend(local_paste(base))

    def own(layer):
        return dict(uuid=_id(item), basis="native_layer", layer=layer)

    if isinstance(item, k.PCB_VIA):
        tented = bool(item.IsTented(mask))
        surface.identity["tented"] = tented
        if not tented and item.IsOnLayer(mask):
            radius = (item.GetWidth(cu) / 2 + item.GetSolderMaskExpansion()) / 1e6
            if radius <= 0:
                raise ValueError("invalid_via_mask_radius")
            surface.mask.append((own("mask"), Region(surface.bore.core, radius)))
        return
    if item.IsOnLayer(mask):
        surface.mask.append(
            (own("mask"), pad_shape(item, cu, k, item.GetSolderMaskExpansion(mask)))
        )
    if item.IsOnLayer(paste):
        offset = item.GetSolderPasteMargin(paste)
        if offset.x != offset.y:
            issues.append(
                dict(
                    uuid=_id(item),
                    layer="F.Paste" if cu == k.F_Cu else "B.Paste",
                    reason="anisotropic_paste_margin",
                    margin_nm=[offset.x, offset.y],
                )
            )
        else:
            surface.paste.append((own("paste"), pad_shape(item, cu, k, offset.x)))


def _closest(left, right, margin):
    if len(left) * len(right) > MAX_PAIRS:
        raise ValueError("aperture_pair_limit")
    candidates = (
        dict(measure(x, y, margin), source=a, target=b) for a, x in left for b, y in right
    )
    return min(candidates, key=lambda v: v["gap_mm"], default=None)


def _local_fill(board, k, cu, issues):
    """A disk covering the entire nearest gap must fit in one saved field."""
    from cec_fill_witness import disk_witness

    probe = disk_witness(board, cu)
    failures = set()

    def backing(net, gap):
        a, b = gap["nearest_mm"]
        x, y = [round((u + v) * 5e5) for u, v in zip(a, b)]
        radius = math.ceil(max(math.hypot(p[0] * 1e6 - x, p[1] * 1e6 - y) for p in (a, b))) + 1002
        evidence = probe(net, (x, y), radius)
        status = evidence["status"]
        if status == "covered":
            gap["fill_witness"] = evidence
            return "saved_fill_across_witness"
        if status == "unknown" and net not in failures:
            issues.append(dict(layer=board.GetLayerName(cu), net=net, reason=evidence["reason"]))
            failures.add(net)
        if status in ("no_same_net_zone", "unknown"):
            return status
        gap["fill_probe"] = evidence
        return "fill_support_unproved"

    return backing


def _observe(land, hole, layer, margin, backing):
    a, b = land.identity, hole.identity
    bore = interception(land.copper, hole.bore, margin)
    outer = measure(land.copper, hole.copper, margin) if hole.copper else None
    mask = _closest(land.mask, hole.mask, margin)
    to_bore = [(dict(uuid=b["uuid"], basis="bore"), hole.bore)]
    to_outer = [(dict(uuid=b["uuid"], basis="outer_land"), hole.copper)] if hole.copper else []
    gaps = dict(
        bore=bore,
        outer_land=outer,
        mask_web=mask,
        mask_to_bore=_closest(land.mask, to_bore, margin),
        paste_to_bore=_closest(land.paste, to_bore, margin),
        paste_to_outer=_closest(land.paste, to_outer, margin),
        paste_to_mask=_closest(land.paste, hole.mask, margin),
    )
    if all(v is None or v["relation"] == "clear" for v in gaps.values()):
        return None
    same = bool(a["net"] and a["net"] == b["net"])
    via = b["drill_kind"] == "via"
    placement = bore["placement"]
    relation = outer["relation"] if outer else "unflashed"
    finish = b.get("finish", {})
    filled = bool(finish.get("filled") and finish.get("capped"))
    support = "not_applicable"
    if same and relation == "near":
        support = backing(a["net"], outer)
    # None of these observations waives the independent clearance or process
    # checks. In particular a finish request never resolves an edge crossing.
    exposed = any(
        gaps[key] and gaps[key]["relation"] in ("overlap", "touch", "uncertain")
        for key in ("mask_to_bore", "paste_to_bore", "mask_web", "paste_to_mask")
    )
    review = True
    if not via:
        if placement in ("crosses_edge", "contained", "touch", "uncertain"):
            rule = "smd_pth_bore_" + placement
        else:
            rule = "smd_pth_" + (relation if relation != "clear" else "aperture_near")
    elif placement == "crosses_edge":
        rule = "via_bore_crosses_land"
    elif placement == "contained":
        rule = "via_in_pad"
        review = not (same and filled and bore["containment_mm"] > 0)
    elif placement in ("touch", "uncertain"):
        rule = "via_bore_" + placement
    elif relation == "near" and support == "saved_fill_across_witness" and not exposed:
        rule = "via_land_fill_backed"
        review = False
    else:
        rule = "via_land_" + (relation if relation != "clear" else "aperture_near")
        # Separated foreign copper is already covered by the drill clearance
        # screen. Preserve that pair in the inventory without a second repair.
        if not same and not exposed and relation in ("near", "clear", "unflashed"):
            review = False
    name = f"{a['reference']}.{a['pad']}"
    target = "via" if via else f"{b['reference']}.{b['pad']}"
    detail = f"{name} / {target}, bore {bore['gap_mm']:.5f} mm"
    if outer:
        detail += f", copper {outer['gap_mm']:.5f} mm"
    if mask:
        detail += f", mask {mask['gap_mm']:.5f} mm"
    if gaps["paste_to_bore"]:
        detail += f", paste to bore {gaps['paste_to_bore']['gap_mm']:.5f} mm"
    if via:
        detail += f", {'filled and capped' if filled else 'finish unconfirmed'}"
    return dict(
        type=rule,
        id=detail,
        layer=layer,
        at_mm=b["at_mm"],
        net=a["net"],
        same_net=same,
        land=a,
        drill=b,
        **gaps,
        zone_support=support,
        filled_and_capped=filled if via else None,
        review_required=review,
        severity="advisory",
        native_uuids=sorted(
            {q for item in (a, b) for q in (item["uuid"], item.get("owner_uuid")) if q}
            | {m["uuid"] for m, _ in land.mask + land.paste + hole.mask + hole.paste}
        ),
        land_openings={kind: [r for r, _ in getattr(land, kind)] for kind in ("mask", "paste")},
        drilled_openings={kind: [r for r, _ in getattr(hole, kind)] for kind in ("mask", "paste")},
    )


def _face(board, k, side, margin, issues, rows):
    from cec_drill_margin import _read_bore, _native_identity

    cu, mask, paste = (
        (k.F_Cu, k.F_Mask, k.F_Paste) if side == "F" else (k.B_Cu, k.B_Mask, k.B_Paste)
    )
    layer = board.GetLayerName(cu)
    stack = tuple(board.GetEnabledLayers().CuStack())
    settings = board.GetDesignSettings()
    local_mask = _openings(board, k, mask, issues)
    local_paste = _openings(board, k, paste, issues)
    backing = _local_fill(board, k, cu, issues)
    lands = []
    holes = []
    for item in [*board.GetPads(), *(v for v in board.GetTracks() if isinstance(v, k.PCB_VIA))]:
        via = isinstance(item, k.PCB_VIA)
        if not item.IsOnLayer(cu) or not via and item.GetAttribute() == k.PAD_ATTRIB_NPTH:
            continue
        try:
            if item.IsBackdrilledOrPostMachined(cu):
                raise ValueError("post_machined_land")
            flashes = item.FlashLayer(cu)
            if via or item.HasHole():
                info = _read_bore(item, stack, k, settings).identity
                bore = capsule(info)
                outer = None
                if flashes:
                    outer = (
                        Region(bore.core, item.GetWidth(cu) / 2e6)
                        if via
                        else pad_shape(item, cu, k)
                    )
                surf = Surface(info, outer, bore)
                info["flashed"] = bool(flashes)
                if not via:
                    info["finish"] = dict(
                        filled=bool(item.GetPrimaryDrillFilledFlag()),
                        capped=bool(item.GetPrimaryDrillCappedFlag()),
                    )
                holes.append(surf)
            elif flashes and item.GetAttribute() in (k.PAD_ATTRIB_SMD, k.PAD_ATTRIB_CONN):
                info = _native_identity(item)
                surf = Surface(info, pad_shape(item, cu, k))
                lands.append(surf)
            else:
                continue
            if not via:
                info["owner_uuid"] = _id(item.GetParentFootprint())
            _add_layers(surf, item, k, cu, mask, paste, local_mask, local_paste, issues)
        except ERRORS as exc:
            issues.append(dict(layer=layer, uuid=_id(item), reason=str(exc)))
    tree = sh.STRtree([hole.envelope() for hole in holes])
    count = 0
    for land in lands:
        for j in sorted(tree.query(land.envelope(), predicate="dwithin", distance=margin + 1e-9)):
            count += 1
            if count > MAX_PAIRS:
                raise ValueError("pad_plating_pair_limit")
            try:
                row = _observe(land, holes[j], layer, margin, backing)
                if row:
                    rows.append(row)
            except ERRORS as exc:
                issues.append(
                    dict(
                        layer=layer,
                        uuid=land.identity["uuid"],
                        drill_uuid=holes[j].identity["uuid"],
                        reason=str(exc),
                    )
                )
    return dict(smd_lands=len(lands), drills=len(holes), candidate_pairs=count)


def audit(path, *, review_mm=DEFAULT_REVIEW_MM):
    import pcbnew as k
    from cec_swig_guard import pin

    if type(review_mm) not in (int, float) or not math.isfinite(review_mm) or review_mm < 0:
        raise ValueError("pad_plating_review_mm requires a finite nonnegative margin")
    pin()
    identity = sha(path)
    board = k.LoadBoard(str(Path(path)))
    if board is None:
        raise ValueError("failed to load native board for pad plating")
    issues, rows, faces = [], [], {}
    for side in ("F", "B"):
        try:
            faces[side] = _face(board, k, side, review_mm, issues, rows)
        except ERRORS as exc:
            issues.append(dict(layer=side + ".Cu", reason=str(exc)))
    if identity != sha(path):
        raise ValueError("Board changed during pad and plating review")
    rows.sort(key=lambda q: (q["layer"], q["type"], q["native_uuids"]))
    partial = {q["drill"]["uuid"] for q in rows if q["type"] == "via_bore_crosses_land"}
    contacts = defaultdict(Counter)
    for row in rows:
        if row["type"] in ("via_bore_crosses_land", "via_in_pad"):
            openings = row["land_openings"]["paste"]
            source = (
                "native_paste"
                if any(item["basis"] == "native_layer" for item in openings)
                else "local_paste"
                if openings
                else "no_paste"
            )
            contacts[source][row["bore"]["placement"]] += 1
    return dict(
        board_sha256=identity,
        complete=not issues,
        review_mm=review_mm,
        release_authority=False,
        faces=faces,
        observations=rows,
        unresolved=issues,
        summary=dict(
            complete=not issues,
            inventory_only=sum(not r["review_required"] for r in rows),
            by_rule=dict(Counter(q["type"] for q in rows)),
            review_count=sum(r["review_required"] for r in rows),
            edge_crossing_vias=len(partial),
            via_contacts_by_land_paste={k: dict(v) for k, v in contacts.items()},
            unresolved=len(issues),
        ),
        scope="Nominal SMD and plated features on each outer face. Positive gaps are separations. Negative gaps indicate overlap. A finish flag records design intent only. Saved fill coverage applies to the local gap witness only.",
    )
