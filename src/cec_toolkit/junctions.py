"""Native, same-layer trace departures at pads, vias and free branches."""

from collections import defaultdict
from itertools import combinations
import math


def ray_angle(left, right):
    """Included angle between outward rays: 180 degrees is through, zero is a foldback."""
    ax, ay = left
    bx, by = right
    return math.degrees(math.atan2(abs(ax * by - ay * bx), ax * bx + ay * by))


def planar_nodes(board, selected, k):
    """Collect native endpoints and outward tangents on their actual foils."""
    nodes = defaultdict(list)
    for t in board.GetTracks():
        if isinstance(t, k.PCB_VIA) or not selected(t.GetNetname()):
            continue
        ends = (t.GetStart(), t.GetEnd())
        for a, z in (ends, ends[::-1]):
            dx, dy = z.x - a.x, z.y - a.y
            if isinstance(t, k.PCB_ARC):
                center = t.GetCenter()
                dx, dy = -(a.y - center.y), a.x - center.x
                mid = t.GetMid()
                if dx * (mid.x - a.x) + dy * (mid.y - a.y) < 0:
                    dx, dy = -dx, -dy
            nodes[t.GetNetCode(), t.GetLayer(), a.x, a.y].append((t, dx, dy))
    return nodes


def _cells(left, top, right, bottom):
    pitch = 2_000_000
    return (
        (x, y)
        for x in range(left // pitch, right // pitch + 1)
        for y in range(top // pitch, bottom // pitch + 1)
    )


def _interior_tangent(track, point, k):
    """Recognize an unsplit trace passing through another trace endpoint, within 2 nm."""
    start, end = track.GetStart(), track.GetEnd()
    if min(math.hypot(point.x - q.x, point.y - q.y) for q in (start, end)) <= 2:
        return None
    if isinstance(track, k.PCB_ARC):
        center = track.GetCenter()
        qx, qy = point.x - center.x, point.y - center.y
        radius = math.hypot(start.x - center.x, start.y - center.y)
        if abs(math.hypot(qx, qy) - radius) > 2:
            return None

        def angle(pt):
            return math.atan2(pt.y - center.y, pt.x - center.x)

        origin = angle(start)
        mid = (angle(track.GetMid()) - origin) % math.tau
        stop = (angle(end) - origin) % math.tau
        here = (angle(point) - origin) % math.tau
        if (mid <= stop and here <= stop) or (mid > stop and here >= stop):
            return -qy, qx
        return None
    dx, dy = end.x - start.x, end.y - start.y
    rx, ry = point.x - start.x, point.y - start.y
    length = math.hypot(dx, dy)
    along = rx * dx + ry * dy
    if length and 0 < along < length * length and abs(rx * dy - ry * dx) <= 2 * length:
        return dx, dy
    return None


def measure(board, nodes, selected, review_angle, k, landing_nodes=None):
    contacts = defaultdict(list)
    trunks = defaultdict(list)
    names = {}
    for net in {code for code, _, _, _ in nodes}:
        names[net] = board.GetNetInfo().GetNetItem(net).GetNetname()

    def index(store, item):
        bounds = item.GetBoundingBox()
        for cell in _cells(
            bounds.GetLeft(), bounds.GetTop(), bounds.GetRight(), bounds.GetBottom()
        ):
            store[item.GetNetCode(), cell].append(item)

    for pad in board.GetPads():
        if selected(pad.GetNetname()):
            index(contacts, pad)
    for item in board.GetTracks():
        if selected(item.GetNetname()):
            index(contacts if isinstance(item, k.PCB_VIA) else trunks, item)

    groups = defaultdict(dict)
    metadata = {}
    for (net, layer, x, y), edges in nodes.items():
        point = k.VECTOR2I(x, y)
        cell = next(_cells(x, y, x, y))
        anchors = []
        for item in contacts[net, cell]:
            if not item.IsOnLayer(layer) or not item.FlashLayer(layer):
                continue
            if isinstance(item, k.PCB_VIA):
                pos = item.GetPosition()
                if math.hypot(x - pos.x, y - pos.y) > item.GetWidth(layer) / 2:
                    continue
                anchor_type, label = "via", ""
            elif item.HitTest(point):
                anchor_type = "pad"
                label = item.GetParentFootprint().GetReference() + "." + item.GetNumber()
            else:
                continue
            anchors.append((anchor_type, label, item))
        if anchors and landing_nodes is not None:
            landing_nodes[net, layer, x, y] = anchors
        explicit = {t.m_Uuid.AsString() for t, _, _ in edges}
        arms = [(t, (dx, dy), "endpoint") for t, dx, dy in edges if dx or dy]
        for t in trunks[net, cell]:
            if t.GetLayer() != layer or t.m_Uuid.AsString() in explicit:
                continue
            ray = _interior_tangent(t, point, k)
            if ray:
                arms.extend(((t, ray, "through+"), (t, (-ray[0], -ray[1]), "through-")))
        if not anchors and len(arms) < 3:
            continue
        # A via-in-pad has one entry under its pad and one under its via. Keep the
        # physical anchors identifiable without mixing projections from different layers.
        for kind, label, item in anchors or [("branch", "", None)]:
            pos = item.GetPosition() if item else point
            uid = item.m_Uuid.AsString() if item else (x, y)
            group = (net, layer, kind, uid)
            metadata[group] = dict(
                net=names[net],
                layer=board.GetLayerName(layer),
                kind=kind,
                contact=label,
                # A centered via and its pad can have identical position and
                # departure tracks. The repair queue keys on the native UUID.
                uuid=uid if item else None,
                at_nm=[pos.x, pos.y],
            )
            for t, direction, sense in arms:
                if item and sense == "endpoint":
                    # A landing-internal segment contributes no external departure.
                    other = t.GetEnd() if t.GetStart() == point else t.GetStart()

                    def inside(q):
                        if kind == "pad":
                            return item.HitTest(q)
                        return math.hypot(q.x - pos.x, q.y - pos.y) <= item.GetWidth(layer) / 2

                    if inside(other) and (not isinstance(t, k.PCB_ARC) or inside(t.GetMid())):
                        continue
                key = (t.m_Uuid.AsString(), sense, x, y)
                groups[group][key] = direction
    results = []
    for group, rays in groups.items():
        if len(rays) < 2:
            continue
        pairs = [
            (ray_angle(a, b), ka[0], kb[0]) for (ka, a), (kb, b) in combinations(rays.items(), 2)
        ]
        angle, first, second = min(pairs)
        rework = None
        if angle <= review_angle:
            rework = dict(
                tool="route_junction_repair",
                guidance=(
                    "Keep the connected branches and their widths. Shift a free split or "
                    "spread the departures at a fixed pad or via. Use tangent arcs to meet "
                    "the retained routes and measure the resulting path lengths."
                ),
            )
        results.append(
            dict(
                **metadata[group],
                arms=len(rays),
                min_departure_deg=round(angle, 5),
                review=angle <= review_angle,
                rework=rework,
                closest_pair=[first, second],
                directions=[
                    dict(
                        uuid=key[0],
                        at_nm=list(key[2:]),
                        heading_deg=round(math.degrees(math.atan2(v[1], v[0])), 5),
                    )
                    for key, v in rays.items()
                ],
            )
        )
    return sorted(
        results, key=lambda r: (r["net"], r["layer"], r["at_nm"], r["kind"], r["contact"])
    )
