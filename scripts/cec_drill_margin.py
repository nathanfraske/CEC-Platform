#!/usr/bin/env python3
"""Read-only nominal drill-to-copper and drill web margin on a KiCad board."""

from argparse import ArgumentParser
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
import json
import math
from pathlib import Path

from shapely import STRtree
from shapely.affinity import scale
from shapely.geometry import LineString, Point, box

from cec_fab_native_geometry import MM, _identity
from cec_hf_channel import native_line
from cec_kelvin_copper_cut import _simple_drill


CAPABILITIES = "https://jlcpcb.com/capabilities/pcb-capabilities"
POFV = "https://jlcpcb.com/news/free-via-in-pad-6-20-layer-pcbs-pofv"
VIA_COVERING = "https://jlcpcb.com/help/article/pcb-via-covering"
IPC_VIA = "https://www.ipc.org/TOC/IPC-4761.pdf"
CHORD_NM = 50
EPSILON_NM = 1e-6


@dataclass(frozen=True)
class Geometry:
    identity: dict
    body: object
    net_code: int
    radius_nm: float = 0
    error_nm: int = 0
    solder_land: bool = False
    native_polygon: object = None

    def bounds(self, gap_nm=0):
        x1, y1, x2, y2 = self.body.bounds
        offset = self.radius_nm + gap_nm
        return box(x1-offset, y1-offset, x2+offset, y2+offset)

    def gap(self, other):
        if other.native_polygon is None:
            distance = self.body.distance(other.body)
        else:
            import pcbnew as k
            # Native filled-zone distance sees the real signed holes and
            # zero-width bridges in KiCad's saved copper. Shapely is only
            # used to index that native polygon's bounding box.
            ends = [k.VECTOR2I(round(x), round(y)) for x, y in self.body.coords]
            polygon = other.native_polygon
            distance = math.sqrt(polygon.SquaredDistance(ends[0]) if len(ends) == 1
                                 else polygon.SquaredDistanceToSeg(k.SEG(*ends)))
        return distance - self.radius_nm - other.radius_nm


def _xy(vector):
    return vector.x, vector.y


def _axis(start, end):
    a, b = _xy(start), _xy(end)
    return Point(a) if a == b else LineString((a, b))


def _native_identity(item):
    row = _identity(item)
    if 'net' not in row and hasattr(item, 'GetNetname'):
        row['net'] = item.GetNetname()
    if row['kind'] in ('PCB_TRACK', 'PCB_ARC'):
        row['span_mm'] = [[x/MM for x in _xy(p)] for p in (item.GetStart(), item.GetEnd())]
    return row


def _code(item):
    return item.GetNetCode() if hasattr(item, 'GetNetCode') else 0


def _finish(item, settings):
    return {
        'filled': bool(item.GetPrimaryDrillFilledFlag() or
                       (item.GetFillingMode() == 0 and settings.m_FillVias)),
        'capped': bool(item.GetPrimaryDrillCappedFlag() or
                       (item.GetCappingMode() == 0 and settings.m_CapVias)),
    }


def _read_bore(item, stack, k, settings):
    if not _simple_drill(item, stack):
        raise ValueError('unsupported_primary_drill')
    shape = item.GetEffectiveHoleShape()
    if shape.Type() != k.SH_SEGMENT or shape.GetWidth() <= 0:
        raise ValueError('unsupported_drill_capsule')
    segment = shape.GetSeg()
    row = _native_identity(item)
    row['bore_width_mm'] = shape.GetWidth()/MM
    row['axis_mm'] = [[x/MM for x in _xy(point)] for point in (segment.A, segment.B)]
    if isinstance(item, k.PCB_VIA):
        row['drill_kind'] = 'via'
        row['finish'] = _finish(item, settings)
        row['nominal_outer_diameters_mm'] = [
            item.GetWidth(layer)/MM for layer in (stack[0], stack[-1])]
    else:
        row['drill_kind'] = 'pth' if item.GetAttribute() == k.PAD_ATTRIB_PTH else 'npth'
    return Geometry(row, _axis(segment.A, segment.B), _code(item), shape.GetWidth()/2)


def _read_foil(item, layer, k):
    row = _native_identity(item)
    code = _code(item)
    if isinstance(item, k.PCB_VIA):
        return [Geometry(row, Point(_xy(item.GetPosition())), code, item.GetWidth(layer)/2)]
    if item.GetClass() == 'PCB_TRACK':
        return [Geometry(row, _axis(item.GetStart(), item.GetEnd()), code, item.GetWidth()/2)]
    if isinstance(item, k.PCB_ARC):
        line = scale(native_line(item, k, CHORD_NM/MM), MM, MM, origin=(0, 0))
        return [Geometry(row, line, code, item.GetWidth()/2, CHORD_NM + 4)]

    if item.GetClass() == 'ZONE':
        if not item.IsFilled() or item.NeedRefill():
            raise ValueError('saved_zone_fill_missing_or_stale')
        native = item.GetFilledPolysList(layer)
        error = 2
    else:
        native = k.SHAPE_POLY_SET()
        item.TransformShapeToPolygon(native, layer, 0, CHORD_NM, k.ERROR_INSIDE, False)
        error = CHORD_NM + 4

    if not native.OutlineCount():
        return []
    bb = native.BBox()
    bounds = box(bb.GetLeft(), bb.GetTop(), bb.GetRight(), bb.GetBottom())
    solder_land = (
        isinstance(item, k.PAD) and not item.HasHole()
        and ((layer == k.F_Cu and item.IsOnLayer(k.F_Paste))
             or (layer == k.B_Cu and item.IsOnLayer(k.B_Paste)))
    )
    return [Geometry(row, bounds, code, error_nm=error, solder_land=solder_land,
                     native_polygon=native)]


def _copper_floor(drill, copper, outer):
    """Apply each published hole clearance to its own foil and feature family."""
    kind = drill.identity['drill_kind']
    track = copper.identity['kind'] in ('PCB_TRACK', 'PCB_ARC')
    if kind == 'via' and (track or not outer):
        return 200_000, 'supplier'
    if kind == 'pth' and not outer:
        return 300_000, 'supplier'
    if kind == 'npth' and track:
        return 200_000, 'supplier'
    # JLCPCB says PTH-to-track on the surface without naming the hole edge.
    # Use 0.28 mm as a conservative hole-edge screen there. Extend the
    # via/NPTH track floor to non-track features on unspecified foils too.
    return (280_000 if kind == 'pth' else 200_000), 'engineering'


def _web_floor(first, second):
    kinds = {first.identity['drill_kind'], second.identity['drill_kind']}
    if kinds == {'via'}:
        return 200_000, 'supplier', False
    if 'via' not in kinds:
        return 450_000, 'supplier', False
    via = first if first.identity['drill_kind'] == 'via' else second
    # Use the stricter POFV spacing even for finish requests that are
    # incomplete. The 0.45 mm mixed-hole screen is advisory for plain vias.
    pofv = any(via.identity['finish'].values())
    return 450_000, 'supplier' if pofv else 'engineering', pofv


def _finding(gap, floor, reserve, error, strict=False):
    if gap + error < floor - EPSILON_NM or (strict and not error and gap <= floor + EPSILON_NM):
        return 'below_floor'
    if gap - error < floor - EPSILON_NM or (strict and gap - error <= floor + EPSILON_NM):
        return 'floor_uncertain'
    if gap - error < floor + reserve - EPSILON_NM:
        return 'within_reserve'
    return None


class _Sweep:
    def __init__(self, report, reserve_nm):
        self.report = report
        self.reserve_nm = reserve_nm
        self.rows = {}

    def observe(self, check, source, target, floor, basis, strict=False, *, layer=None, land=None):
        gap = source.gap(target)
        error = source.error_nm + target.error_nm
        status = _finding(gap, floor, self.reserve_nm, error, strict)
        if status is None:
            return
        row = dict(check=check, status=status, basis=basis, source=source.identity,
                   target=target.identity, gap_mm=round(gap/MM, 9),
                   floor_mm=floor/MM, margin_mm=round((gap-floor)/MM, 9),
                   geometry_error_nm=error, comparator='>' if strict else '>=')
        if layer is not None:
            row.update(layer=layer, drill_owner_land_flashed=land is not None)
            if land is not None and source.identity['drill_kind'] == 'via':
                row['nominal_via_land_to_target_mm'] = round(
                    (gap + source.radius_nm - land.radius_nm)/MM, 9)
        key = (check, layer, source.identity['uuid'], target.identity['uuid'])
        if key not in self.rows or row['gap_mm'] < self.rows[key]['gap_mm']:
            self.rows[key] = row

    def web(self, bores):
        tree = STRtree([drill.bounds() for drill in bores])
        for i, source in enumerate(bores):
            for j in tree.query(source.bounds(450_000 + self.reserve_nm)):
                if j <= i:
                    continue
                target = bores[j]
                floor, basis, strict = _web_floor(source, target)
                self.observe('drill_web', source, target, floor, basis, strict)

    def copper(self, bores, foil, layer_name, outer):
        tree = STRtree([copper.bounds() for copper in foil])
        lands = {item.identity['uuid']: item for item in foil
                 if item.identity['kind'] in ('PAD', 'PCB_VIA')}
        stats = self.report['foils'][layer_name]
        stats['copper_objects'] = len({copper.identity['uuid'] for copper in foil})
        stats['drilled_owners_without_flashed_land'] = sum(
            bore.identity['uuid'] not in lands for bore in bores
            if bore.identity['drill_kind'] != 'npth')
        stats['same_net_copper_exclusions'] = 0
        for source in bores:
            uid = source.identity['uuid']
            land = lands.get(uid)
            for index in tree.query(source.bounds(300_000 + self.reserve_nm + CHORD_NM + 4)):
                target = foil[index]
                if target.identity['uuid'] == uid:
                    continue
                if (source.net_code > 0 and source.net_code == target.net_code
                        and source.identity['drill_kind'] != 'npth'):
                    stats['same_net_copper_exclusions'] += 1
                    if outer and source.identity['drill_kind'] == 'via' and target.solder_land:
                        self.solder_land(source, target, layer_name)
                    continue
                floor, basis = _copper_floor(source, target, outer)
                self.observe('drill_to_copper', source, target, floor, basis,
                             layer=layer_name, land=land)

    def solder_land(self, source, target, layer):
        gap = source.gap(target)
        if gap > target.error_nm:
            return
        overlap = 'overlap' if gap < -target.error_nm else 'at_approximation_boundary'
        finish = source.identity['finish']
        self.report['solder_land_hole_contacts'].append(dict(
            layer=layer, via=source.identity, solder_land=target.identity,
            nominal_gap_mm=round(gap/MM, 9), contact=overlap,
            filled_and_capped=finish['filled'] and finish['capped']))


def audit_board(board, *, reserve_mm=0.05):
    """Measure near-floor nominal geometry using the board's saved zone fills."""
    import pcbnew as k

    if isinstance(reserve_mm, bool) or not math.isfinite(reserve_mm) or reserve_mm < 0:
        raise ValueError('reserve must be finite and nonnegative')
    stack = tuple(board.GetEnabledLayers().CuStack())
    footprints = list(board.GetFootprints())
    pads, tracks = list(board.GetPads()), list(board.GetTracks())
    vias = [item for item in tracks if isinstance(item, k.PCB_VIA)]
    drill_items = vias + [pad for pad in pads if pad.HasHole()]
    graphics = [*board.GetDrawings(), *(item for fp in footprints for item in fp.GraphicalItems())]
    zones = [*board.Zones(), *(zone for fp in footprints for zone in fp.Zones())]
    conductors = pads + tracks + graphics + [zone for zone in zones if not zone.GetIsRuleArea()]
    coverage, bores = [], []
    settings = board.GetDesignSettings()

    # Resolve native connected-only flash policies, including saved fills.
    # Native graph rebuilding can propagate a pad's net onto an overlapping
    # foreign track. Preserve every original native net for this audit.
    original_nets = [(item, item.GetNetCode()) for item in conductors
                     if hasattr(item, 'GetNetCode')]
    try:
        if not board.GetConnectivity().Build(board):
            raise RuntimeError('native_connectivity_build_failed')
    finally:
        for item, code in original_nets:
            if item.GetNetCode() != code:
                item.SetNetCode(code)
    for item in sorted(drill_items, key=lambda item: item.m_Uuid.AsString()):
        try:
            bores.append(_read_bore(item, stack, k, settings))
        except (RuntimeError, ValueError) as exc:
            coverage.append(dict(item=_native_identity(item), stage='drill', reason=str(exc)))

    report = dict(
        schema=1, profile='jlcpcb_mechanical_through', reserve_mm=reserve_mm,
        release_authority=False, complete=False,
        sources=dict(capabilities=CAPABILITIES, pofv=POFV, via_covering=VIA_COVERING,
                     ipc_via_protection=IPC_VIA),
        board_layer_count=len(stack), drill_items=len(drill_items),
        drills_by_kind=dict(sorted(Counter(bore.identity['drill_kind'] for bore in bores).items())),
        foils={}, unsupported=coverage, solder_land_hole_contacts=[],
        notes=[
            'Nominal native drill capsules against saved copper. Finish and registration require CAM confirmation.',
            'Drill web is independent of net. Same-net native copper is excluded from plated-bore clearance.',
            'A missing inner land leaves the native drill capsule in place.',
            'Solder-land contacts use copper on same-net pads with paste-layer membership. Mask openings and paste shrink are outside this scan.',
            'HDI, backdrill and secondary or tertiary bores are outside this process screen.',
        ])

    sweep = _Sweep(report, reserve_mm*MM)
    sweep.web(bores)
    for layer in stack:
        name = board.GetLayerName(layer)
        report['foils'][name] = {}
        foil = []
        for item in conductors:
            if not item.IsOnLayer(layer):
                continue
            if isinstance(item, (k.PAD, k.PCB_VIA)) and not item.FlashLayer(layer):
                continue
            if isinstance(item, (k.PAD, k.PCB_VIA)) and item.IsBackdrilledOrPostMachined(layer):
                coverage.append(dict(item=_native_identity(item), stage='foil', layer=name,
                                     reason='backdrilled_or_postmachined_land'))
                continue
            # A bare NPTH PAD has no metal when its pad outline matches the
            # bore. FlashLayer also preserves deliberately larger NPTH lands.
            try:
                foil.extend(_read_foil(item, layer, k))
            except (AttributeError, RuntimeError, ValueError) as exc:
                coverage.append(dict(item=_native_identity(item), stage='foil', layer=name,
                                     reason=str(exc)))
        sweep.copper(bores, foil, name, layer in (k.F_Cu, k.B_Cu))

    via_sizes = Counter()
    for bore in bores:
        if bore.identity['drill_kind'] == 'via':
            via_sizes[(bore.identity['bore_width_mm'], tuple(bore.identity['nominal_outer_diameters_mm']),
                       *bore.identity['finish'].values())] += 1
    report['via_finish_inventory'] = [
        dict(drill_mm=drill, nominal_outer_diameters_mm=list(diameters),
             filled=filled, capped=capped, count=count,
             jlc_small_via_cost_screen=(drill < .20 or
                                        (drill in (.20, .25) and min(diameters) < .45)))
        for (drill, diameters, filled, capped), count in sorted(via_sizes.items())]
    report['solder_land_hole_contacts'].sort(
        key=lambda row: (row['layer'], row['via']['uuid'], row['solder_land']['uuid']))
    report['complete'] = not coverage
    report['unsupported'].sort(key=lambda row: (row['stage'], row.get('layer', ''), row['item']['uuid']))
    report['findings'] = sorted(sweep.rows.values(), key=lambda row: (
        row['basis'] != 'supplier', row['margin_mm'], row['check'], row.get('layer', ''),
        row['source']['uuid'], row['target']['uuid']))
    report['counts'] = {
        **{f'{basis}_{status}': sum(row['basis'] == basis and row['status'] == status
                                   for row in report['findings'])
           for basis in ('supplier', 'engineering')
           for status in ('below_floor', 'floor_uncertain', 'within_reserve')},
        'solder_land_contacts_without_both_native_finish_flags': sum(
            not row['filled_and_capped'] for row in report['solder_land_hole_contacts']),
    }
    supplier = [row for row in report['findings']
                if row['basis'] == 'supplier' and row['status'] == 'below_floor']
    affected = {row['source']['uuid'] for row in supplier}
    affected.update(row['target']['uuid'] for row in supplier if row['check'] == 'drill_web')
    report['summary'] = dict(
        **report['counts'], distinct_drills_below_supplier_floor=len(affected),
        supplier_below_floor_by_layer=dict(sorted(Counter(
            row.get('layer', 'drill_web') for row in supplier).items())),
        supplier_below_floor_by_copper_kind=dict(sorted(Counter(
            row['target']['kind'] for row in supplier if row['check'] == 'drill_to_copper').items())),
        unsupported_features=len(coverage), complete=report['complete'],
        via_solder_land_contacts=len(report['solder_land_hole_contacts']))
    return report


def audit(board_path, *, reserve_mm=0.05):
    """Load an immutable native snapshot and report findings with its SHA-256."""
    import pcbnew as k
    from cec_swig_guard import pin

    pin()
    path = Path(board_path).resolve()
    before = sha256(path.read_bytes()).hexdigest()
    report = audit_board(k.LoadBoard(str(path)), reserve_mm=reserve_mm)
    if sha256(path.read_bytes()).hexdigest() != before:
        raise RuntimeError('board changed during the read-only drill audit')
    report.update(board=str(path), board_sha256=before, kicad_version=k.Version())
    return report


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('board', type=Path)
    parser.add_argument('--reserve-mm', type=float, default=0.05)
    parser.add_argument('--json', type=Path, help='Save the full report')
    parser.add_argument('--fail-below-floor', action='store_true',
                        help='Exit 1 when a published supplier floor is violated')
    args = parser.parse_args()
    if args.json and args.json.resolve() == args.board.resolve():
        parser.error('report path must differ from the native board')
    result = audit(args.board, reserve_mm=args.reserve_mm)
    if args.json:
        args.json.write_text(json.dumps(result, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        print(json.dumps(dict(complete=result['complete'], counts=result['counts']), sort_keys=True))
    else:
        print(json.dumps(result, indent=2, sort_keys=True))
    if not result['complete']:
        return 2
    return int(args.fail_below_floor and result['counts']['supplier_below_floor'] > 0)


if __name__ == '__main__':
    raise SystemExit(main())
