"""Small native witnesses against saved KiCad fill, without a refill or polygon repair."""

from collections import defaultdict
import math


def disk_witness(board, layer):
    """Probe one integer-nm disk against the named net on a single foil.

    A single native outline must contain the disk for positive coverage.
    A fractured bridge can prevent proof, never supply it. A negative proof
    requires distance to *all* saved material to exceed the disk radius.
    """
    import pcbnew as k

    zones = defaultdict(list)
    for zone in board.Zones():
        if zone.IsOnLayer(layer) and not zone.GetIsRuleArea():
            zones[zone.GetNetname()].append(zone)
    cache = {}

    def probe(net, center_nm, radius_nm):
        point = k.VECTOR2I(*center_nm)
        result = dict(center_nm=list(center_nm), radius_nm=radius_nm)
        if net not in zones:
            return dict(result, status="no_same_net_zone")
        try:
            if net not in cache:
                shapes = []
                for zone in sorted(zones[net], key=lambda z: z.m_Uuid.AsString()):
                    if not zone.IsFilled() or zone.NeedRefill():
                        raise ValueError("missing_or_stale_fill")
                    shape = zone.GetFilledPolysList(layer)
                    if shape.OutlineCount():
                        shapes.append((zone.m_Uuid.AsString(), shape))
                cache[net] = shapes
            # SquaredDistance includes the filled interior. It cannot prove
            # containment by distance to the edge. Test each chain for that.
            closest = None
            for uuid, poly in cache[net]:
                squared = poly.SquaredDistance(point)
                if squared < 0:
                    raise ValueError("invalid_fill_distance")
                closest = min(closest, squared) if closest is not None else squared
                if not poly.Contains(point):
                    continue
                closest = 0
                for idx in range(poly.OutlineCount()):
                    if not poly.Contains(point, idx):
                        continue
                    if poly.COutline(idx).Distance(point, True) <= radius_nm:
                        continue
                    if any(
                        poly.CHole(idx, h).Distance(point, False) <= radius_nm
                        for h in range(poly.HoleCount(idx))
                    ):
                        continue
                    return dict(result, status="covered", zone_uuid=uuid, outline=idx)
            if closest is None:
                return dict(result, status="empty_saved_fill")
            status = "clear_of_saved_fill" if closest > radius_nm**2 else "coverage_unproved"
            return dict(result, status=status, nearest_fill_nm=math.isqrt(int(closest)))
        except (ValueError, RuntimeError, AttributeError, TypeError, OverflowError) as exc:
            return dict(result, status="unknown", reason=str(exc))

    return probe
