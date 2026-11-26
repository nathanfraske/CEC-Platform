"""Bounded native corridor displacement and exact rollback geometry.

These proposal helpers grant no electrical, clearance or manufacturing admission.
The completed bulk transaction independently receives actual final geometry.
"""
import math
import pcbnew
import cec_constraints as K


def _mm(v):
    return v / 1e6

def _nm(v):
    return int(round(v * 1e6))

def _fp(board, ref):
    for fp in board.GetFootprints():
        if fp.GetReference() == ref:
            return fp
    return None

def _pad_dist(a, b):
    return K._min_pad_dist_mm(a, b)

def _cluster(board, fp, cluster_mm=4.0):
    """The footprint's owned LOCAL passives -- C*/R* within cluster_mm that share a net with it
    (its decoupling / local network). These travel WITH the part so the cluster stays intact."""
    fnets = {(p.GetNetname() or "") for p in fp.Pads()} - {""}
    out = []
    for o in board.GetFootprints():
        r = o.GetReference()
        if o is fp or not (r.startswith("C") or r.startswith("R")):
            continue
        onets = {(p.GetNetname() or "") for p in o.Pads()} - {""}
        if (fnets & onets) and _pad_dist(fp, o) <= cluster_mm:
            out.append(o)
    return sorted(out, key=lambda c: c.GetReference())

def _move(fp, dx_mm, dy_mm):
    p = fp.GetPosition()
    fp.SetPosition(pcbnew.VECTOR2I(p.x + _nm(dx_mm), p.y + _nm(dy_mm)))

def nearest_evict_delta(cx, cy, band, margin=1.5):
    """The (dx,dy) mm that carries a body at (cx,cy) just PAST the nearest edge of band=(x0,x1,y0,y1).
    The ONE canonical eviction displacement -- shared by apply_corridor_evict (loop tier) and
    cec_router.corridor_evict_repair (manager tier) so the two cannot drift. Pure (no pcbnew).
    Diagonal-tie break is deterministic: left, then right, then up, then down."""
    x0, x1, y0, y1 = band
    moves = [(cx - x0, (-(cx - x0) - margin, 0.0)),    # left edge
             (x1 - cx, (x1 - cx + margin, 0.0)),       # right edge
             (cy - y0, (0.0, -(cy - y0) - margin)),    # top edge
             (y1 - cy, (0.0, y1 - cy + margin))]       # bottom edge
    return min(moves, key=lambda m: m[0])[1]

def apply_corridor_evict(board, ref, band, margin=1.5, fence=None):
    """PLACEMENT corridor lever: move *ref* (+ its owned passive cluster) OUT of a foreign high-current
    corridor *band*=(x0,x1,y0,y1), past the NEAREST band edge + margin. A SENSITIVE body inside a
    foreign band cuts the pour -- the worst corridor fault. Like the routing corridor-avoid keepout and
    the manager place_cluster, this moves DIRECTLY (no collision back-off): the eviction is non-negotiable,
    and any courtyard overlap it opens is resolved by the subsequent separate/legalize passes (the
    iterative refine model). moved_refs feed the signal-net reroute. Clamped on-board.

    fence (PL-04 defense-in-depth): a {refs:set(),...} guard -- a fenced ref (pinned / Kelvin / sense
    IC) is REFUSED at the lever itself (no-op None), alongside the cluster-exclude + containment guard.
    Returns a `restore` record (pre-move poses of exactly the refs moved) for two-phase rollback (PL-06)."""
    a = _fp(board, ref)
    if not a:
        return None
    if ref in (fence or {}).get("refs", set()):
        return None                                       # PL-04: lever-level fence wall (defense-in-depth)
    x0, x1, y0, y1 = band
    cx, cy = _mm(a.GetPosition().x), _mm(a.GetPosition().y)
    # CONTAINMENT GUARD (panel G1): only evict a part whose body is ACTUALLY inside the band NOW. The
    # refine() directive is computed at iter start; an earlier mover (e.g. the Kelvin `adjacent` pull)
    # may have already relocated the part home -- re-evicting from a stale snapshot would shove it back
    # in AND (via the cluster) drag the corridor shunt, a false-clean. No-op if it is no longer inside.
    if not (x0 <= cx <= x1 and y0 <= cy <= y1):
        return None
    dx, dy = nearest_evict_delta(cx, cy, band, margin)    # PL-03: the ONE canonical displacement
    # carry ONLY the part's own passive cluster -- NEVER a structural corridor part (a shunt RS*/a
    # connector J*), or evicting an INA would drag the band-defining shunt and corrupt the corridor.
    cluster = [c for c in _cluster(board, a)
               if not c.GetReference().upper().startswith(("RS", "J"))]
    moved = [a] + cluster
    # PL-06: capture byte-exact pre-move poses (raw nm ints + degrees) BEFORE moving, for rollback.
    restore = {fp.GetReference(): (fp.GetPosition().x, fp.GetPosition().y, fp.GetOrientationDegrees())
               for fp in moved}
    _move(a, dx, dy)
    for c in cluster:
        _move(c, dx, dy)
    return {"op": "evict", "ref": ref, "band": [round(v, 1) for v in band],
            "delta": (round(dx, 2), round(dy, 2)), "out": True,
            "moved_mm": round(math.hypot(dx, dy), 2),
            "moved_refs": [ref] + [c.GetReference() for c in cluster],
            "restore": restore}

def restore_poses(board, restore):
    """PL-06 rollback: set each footprint named in `restore` back to its captured (x_nm, y_nm, rot_deg)
    pose. Byte-exact (raw nm integers + degrees). Returns the count restored."""
    n = 0
    for ref, pose in (restore or {}).items():
        fp = _fp(board, ref)
        if fp:
            x, y, rot = pose
            fp.SetPosition(pcbnew.VECTOR2I(int(x), int(y)))
            fp.SetOrientationDegrees(rot)
            n += 1
    return n
