"""Review two-foil detours using the saved bare-board connectivity. Never edit copper."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path

NM = 1_000_000
MIN_RUN_MM = 2.0
MIN_WIDTHS = 4
MAX_GRAPH_ITEMS = 500_000  # Across all cut trials in one audit.


def _id(item):
    return item.m_Uuid.AsString()


def _xy(p):
    return p.x, p.y


def _mm(point):
    return [round(value / NM, 6) for value in point]


@dataclass(frozen=True)
class Span:
    track: object
    start: tuple
    end: tuple
    lo: float
    hi: float

    def at(self, distance):
        f = (distance - self.lo) / (self.hi - self.lo)
        return tuple(a + (b - a) * f for a, b in zip(self.start, self.end))


def _walk(point, track, joints, barrels):
    """Walk outward from the via, stopping at splits, arcs and other barrels."""
    layer = track.GetLayer()
    distance = 0
    while track.GetClass() == "PCB_TRACK":
        a, b = _xy(track.GetStart()), _xy(track.GetEnd())
        end = b if a == point else a
        length = math.dist(point, end)
        if not length or track.GetWidth() <= 0:
            return
        yield Span(track, point, end, distance, distance + length)
        distance += length
        edges = joints[end][layer]
        if end in barrels or len(edges) != 2:
            return
        track = edges[1] if edges[0] is track else edges[0]
        point = end


def _corridor(left, right):
    """Longest matching prefix, measured to a real vertex of either route."""
    spans = [next(left, None), next(right, None)]
    legs = [[], []]
    length = width = peak = 0
    while all(spans):
        end = min(s.hi for s in spans)
        widths = [s.track.GetWidth() for s in spans]
        # At equal distance out from the via the separation vector is affine
        # between consecutive knots. Its norm is bounded by the two end values.
        gaps = [math.dist(*(s.at(d) for s in spans)) for d in (length, end)]
        if max(gaps) > sum(widths) / 2:
            break
        width = max(width, *widths)
        peak = max(peak, *gaps)
        length = end
        for i, walk in enumerate((left, right)):
            if spans[i].lo < end and (not legs[i] or legs[i][-1] is not spans[i]):
                legs[i].append(spans[i])
            if spans[i].hi == end:
                spans[i] = next(walk, None)
    if length >= max(MIN_RUN_MM * NM, MIN_WIDTHS * width):
        return legs, length, width, peak


def _candidates(k, tracks):
    joints = defaultdict(lambda: defaultdict(list))
    barrels = defaultdict(list)
    for track in tracks:
        if isinstance(track, k.PCB_VIA):
            barrels[_xy(track.GetPosition())].append(track)
        else:
            for p in (track.GetStart(), track.GetEnd()):
                joints[_xy(p)][track.GetLayer()].append(track)
    for point, vias in sorted(barrels.items()):
        for via in sorted(vias, key=_id):
            entries = [
                ts[0]
                for layer, ts in sorted(joints[point].items())
                if len(ts) == 1 and via.IsOnLayer(layer) and via.FlashLayer(layer)
            ]
            for a, b in combinations(entries, 2):
                match = _corridor(
                    _walk(point, a, joints, barrels), _walk(point, b, joints, barrels)
                )
                if match:
                    yield via, match


def _gap(k, board, leg, length, width):
    """Make a two-width gap in the middle of one leg in a private graph only.

    Removing an entire long track could sever copper beyond the fold. Keep
    both tails, even when the cut straddles one or more short jogs.
    """
    lo, hi = length / 2 - width, length / 2 + width
    omit, tails = set(), []
    for s in leg:
        if s.hi <= lo or s.lo >= hi:
            continue
        omit.add(_id(s.track))
        for a, b in ((s.lo, min(lo, s.hi)), (max(hi, s.lo), s.hi)):
            if a >= b:
                continue
            start, end = (tuple(map(round, s.at(x))) for x in (a, b))
            if start == end:
                continue
            tail = k.PCB_TRACK(board)
            tail.SetNet(s.track.GetNet())
            tail.SetLayer(s.track.GetLayer())
            tail.SetWidth(s.track.GetWidth())
            tail.SetStart(k.VECTOR2I(*start))
            tail.SetEnd(k.VECTOR2I(*end))
            tails.append(tail)
    return omit, tails


def _reach(k, items, sources, omit=(), tails=()):
    graph = k.CONNECTIVITY_DATA()
    for obj in (*items, *tails):
        if _id(obj) not in omit and not graph.Add(obj):
            raise ValueError("native_connectivity_rejected_item")
    return [{_id(src)} | {_id(o) for o in graph.GetConnectedItems(src)} for src in sources]


def _ready_zone(k, zone):
    """KiCad may accept a zone but ignore its copper without triangulation."""
    if not zone.IsFilled() or zone.NeedRefill():
        raise ValueError("saved_fill_unavailable_or_stale")

    def ready(item):
        for layer in item.GetLayerSet().CuStack():
            fill = item.GetFilledPolysList(layer)
            if fill.OutlineCount() and (
                not fill.IsTriangulationUpToDate() or not fill.TriangulatedPolyCount()
            ):
                return False
        return True

    if ready(zone):
        return zone
    # SetFilledPolysList can leave the cache cold on in-memory boards.
    # Populate only the private copy, without asking KiCad to refill.
    copy = k.ZONE(zone)
    copy.CacheTriangulation()
    if not ready(copy):
        raise ValueError("native_fill_triangulation_unavailable")
    return copy


def _classify(k, board, items, via, legs, length, width):
    pads = {_id(o): o for o in items if isinstance(o, k.PAD)}
    if len({_id(o) for o in items}) != len(items):
        raise ValueError("ambiguous_native_identity")
    items = [_ready_zone(k, o) if isinstance(o, k.ZONE) else o for o in items]
    if any(o.GetClass() not in {"PCB_TRACK", "PCB_VIA", "PCB_ARC", "PAD", "ZONE"} for o in items):
        raise ValueError("unsupported_net_copper")
    entries = [leg[0].track for leg in legs]
    (before,) = _reach(k, items, [via])
    if any(_id(t) not in before for t in entries):
        raise ValueError("via_entry_not_connected")
    sides = _reach(k, items, entries, {_id(via)})
    if _id(entries[1]) in sides[0]:
        return dict(status="alternate_path", reason="via_bypassed")
    terminals = [side & pads.keys() & before for side in sides]
    if not all(terminals):
        return dict(status="no_terminal_pair", reason="unanchored_leg")
    if terminals[0] & terminals[1]:
        raise ValueError("inconsistent_terminal_partition")
    witnesses = []
    for i, leg in enumerate(legs):
        omit, tails = _gap(k, board, leg, length, width)
        (reached,) = _reach(k, items, [via], omit, tails)
        if not terminals[1 - i] <= reached:
            raise ValueError("opposite_leg_changed")
        lost = terminals[i] - reached
        if not lost:
            return dict(status="alternate_path", reason="leg_bypassed", leg=i)
        # Only pads isolated by both the via cut AND this individual leg cut
        # witness a series route. Keep duplicate pad numbers physically distinct.
        witnesses.append(
            [
                dict(
                    uuid=u,
                    pad=pads[u].GetParentFootprint().GetReference() + "." + pads[u].GetNumber(),
                )
                for u in sorted(lost)
            ]
        )
    return dict(status="series", terminal_witnesses=witnesses)


def _other_copper(k, board):
    for pad in board.GetPads():
        if pad.GetAttribute() != k.PAD_ATTRIB_NPTH:
            yield pad
    for owner in (board, *board.GetFootprints()):
        for zone in owner.Zones():
            if not zone.GetIsRuleArea():
                yield zone
        graphics = owner.GetDrawings() if owner is board else owner.GraphicalItems()
        for drawing in graphics:
            if hasattr(drawing, "GetNetname") and drawing.GetNetname():
                yield drawing


def audit_board(board, *, net=None):
    """Screen saved tracks without refilling, deleting, or granting repair authority."""
    import pcbnew as k

    if net is not None and (not net or board.FindNet(net) is None):
        raise ValueError("unknown_foldback_net")
    pools = defaultdict(list)
    for track in board.GetTracks():
        name = track.GetNetname()
        if name and (net is None or name == net):
            pools[name].append(track)
    candidates = {name: list(_candidates(k, tracks)) for name, tracks in pools.items()}
    candidates = {name: rows for name, rows in candidates.items() if rows}
    if candidates:
        for obj in _other_copper(k, board):
            name = obj.GetNetname()
            if name in candidates:
                pools[name].append(obj)

    rows = []
    remaining = MAX_GRAPH_ITEMS
    for name in sorted(candidates, key=lambda n: (len(pools[n]), n)):
        items = pools[name]
        for via, (legs, length, width, peak) in candidates[name]:
            layers = [leg[0].track.GetLayer() for leg in legs]
            tracks = [s.track for leg in legs for s in leg]
            row = dict(
                net=name,
                at_mm=_mm(_xy(via.GetPosition())),
                via_uuid=_id(via),
                layers=[board.GetLayerName(layer) for layer in layers],
                layer_ids=layers,
                track_uuids=[_id(t) for t in tracks],
                locked=any(o.IsLocked() for o in [via, *tracks]),
                leg_length_mm=round(length / NM, 6),
                combined_length_mm=round(2 * length / NM, 6),
                ends_mm=[_mm(leg[-1].at(length)) for leg in legs],
                peak_separation_mm=round(peak / NM, 6),
                max_width_mm=width / NM,
                retirement_or_shortcut_authorized=False,
            )
            cost = 4 * len(items) + 4
            try:
                if cost > remaining:
                    raise ValueError("native_cut_budget_exhausted")
                remaining -= cost
                row.update(_classify(k, board, items, via, legs, length, width))
            except (RuntimeError, ValueError) as exc:
                row.update(status="unverified", reason=str(exc))
            rows.append(row)
    counts = Counter(r["status"] for r in rows)
    return dict(
        complete=not counts["unverified"],
        net=net,
        candidate_count=len(rows),
        series_count=counts["series"],
        unverified_count=counts["unverified"],
        alternate_path_count=counts["alternate_path"],
        no_terminal_pair_count=counts["no_terminal_pair"],
        min_leg_mm=MIN_RUN_MM,
        min_leg_widths=MIN_WIDTHS,
        scope="straight chains at via centers, saved native same-net copper",
        candidates=rows,
        release_authority=False,
    )


def main():
    import pcbnew as k

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("board", type=Path)
    parser.add_argument("--net", help="Exact net name, default all routed nets")
    args = parser.parse_args()
    try:
        digest = hashlib.sha256(args.board.read_bytes()).hexdigest()
        board = k.LoadBoard(str(args.board))
        if not board:
            raise ValueError("board_load_failed")
        report = audit_board(board, net=args.net)
        if hashlib.sha256(args.board.read_bytes()).hexdigest() != digest:
            raise ValueError("board_changed_during_audit")
    except (OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(dict(report, board_sha256=digest), indent=2, sort_keys=True))
    return 0 if report["complete"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
