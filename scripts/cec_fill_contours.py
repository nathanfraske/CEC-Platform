"""Read KiCad linear contours without native polygon normalization.

A saved hole can be attached to its shell by a path traversed in both
directions. Recover only literal cycles, in integer board units. Nothing here
snaps points, drops small islands, infers copper from an outline or refills.
"""

from collections import Counter, defaultdict


class ContourError(ValueError):
    def __init__(self, reason, point=None, hole=None):
        self.hole = hole
        if point is not None:
            reason += f"[{point[0] / 1e6} {point[1] / 1e6}]"
        super().__init__(reason)


def _points(chain):
    if chain.ArcCount():
        raise ContourError("unlinearized native contour")
    pts = [(p.x, p.y) for p in (chain.CPoint(i) for i in range(chain.PointCount()))]
    if pts and pts[0] == pts[-1]:
        pts.pop()
    if len(pts) < 3:
        raise ContourError("degenerate native contour")
    return pts


def _edges(pts):
    return zip(pts, pts[1:] + pts[:1])


def twice_area(pts):
    return sum(a * d - b * c for (a, b), (c, d) in _edges(pts))


def _cycles(pts):
    # In particular, do not send already-simple, nanometre-scale islands to
    # SHAPE_POLY_SET.Unfracture. It can crash on sets without a single cut.
    if len(set(pts)) == len(pts):
        return pts, []
    directed = Counter(_edges(pts))
    outgoing = {}
    incoming = set()
    bridge = defaultdict(set)
    for (a, b), n in directed.items():
        if n != 1 or a == b:
            raise ContourError("repeated or zero native edge", a)
        if (b, a) in directed:
            bridge[a].add(b)
        else:
            if a in outgoing or b in incoming:
                raise ContourError("Ring Self-intersection", a if a in outgoing else b)
            outgoing[a] = b
            incoming.add(b)
    if not outgoing or outgoing.keys() != incoming:
        raise ContourError("missing or open native boundary")
    # Removing zero-width paths must leave one shell with one new ring per
    # independent attachment. Reject a doubled spur, cycle or floating cut.
    pending = set(bridge)
    rank = 0
    while pending:
        todo = [pending.pop()]
        vertices = edges = attachments = 0
        while todo:
            here = todo.pop()
            vertices += 1
            edges += len(bridge[here])
            attachments += here in outgoing
            if len(bridge[here]) == 1 and here not in outgoing:
                raise ContourError("dangling hole bridge", here)
            for there in bridge[here]:
                if there in pending:
                    pending.remove(there)
                    todo.append(there)
        if edges != 2 * (vertices - 1) or attachments < 2:
            raise ContourError("invalid native bridge tree")
        rank += attachments - 1
    loops = []
    while outgoing:
        start = at = next(iter(outgoing))
        loop = []
        while True:
            loop.append(at)
            at = outgoing.pop(at)
            if at == start:
                break
        if len(loop) < 3:
            raise ContourError("degenerate native cycle", start)
        loops.append(loop)
    if len(loops) != rank + 1:
        raise ContourError("native bridge rank changed")
    before = twice_area(pts)
    outer = [p for p in loops if twice_area(p) * before > 0]
    inner = [p for p in loops if twice_area(p) * before < 0]
    if len(outer) != 1 or len(inner) != rank or sum(map(twice_area, loops)) != before:
        raise ContourError("ambiguous native bridge winding")
    return outer[0], inner


def contours(poly, index):
    shell, holes = _cycles(_points(poly.COutline(index)))
    for j in range(poly.HoleCount(index)):
        try:
            ring = _points(poly.CHole(index, j))
            if len(set(ring)) != len(ring):
                raise ContourError("non-simple explicit hole")
            holes.append(ring)
        except ContourError as exc:
            exc.hole = j
            raise
    return shell, holes


def rebuild(poly, check=lambda: None):
    """Private copy for callers requiring a native polyset. Keep the input untouched."""
    import pcbnew as k

    result = k.SHAPE_POLY_SET()
    for i in range(poly.OutlineCount()):
        check()
        shell, holes = contours(poly, i)
        outer = result.NewOutline()
        for j, ring in enumerate([shell, *holes]):
            h = result.NewHole(outer) if j else -1
            for n, (x, y) in enumerate(ring):
                if n % 2048 == 0:
                    check()
                result.Append(x, y, outer, h)
    return result
