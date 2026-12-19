"""Replay copper geometry on routed references. A clean screen grants no release authority."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys

import pcbnew

from cec_beta_manifest import STANDARD_MAIN_BOARDS
import cec_constraints as checks


ROOT = Path(__file__).resolve().parents[1]


def review(path):
    """Keep all native witnesses, including hits beyond the dashboard's display limit."""
    path = Path(path).resolve(strict=True)
    board = pcbnew.LoadBoard(str(path))
    ids = Counter(t.m_Uuid.AsString() for t in board.GetTracks())
    duplicates = sorted(k for k, n in ids.items() if n > 1)
    netclass = checks.CHECKERS["netclass-geometry-conformance"](board, str(path), {})
    small = netclass[2] if len(netclass) > 2 else []
    tracks, vias = checks._foreign_pour_records(board, str(path))
    laid = checks.laid_pour_incursion_summary(board, item_limit=None)
    same, foreign, _ = checks._via_pad_overlaps(board)
    counts = {
        "duplicate_route_ids": len(duplicates),
        "netclass": sum(row["count"] for row in small),
        "corridor_tracks": None if tracks is None else len(tracks),
        "corridor_vias": None if vias is None else len(vias),
        "zone_pads": laid["n_parts"],
        "zone_tracks": laid["n_tracks"],
        "zone_vias": laid["n_vias"],
        "unqualified_via_pad": len(same) + len(foreign),
    }
    clear = (netclass[0] is True and laid["status"] in ("ok", "na")
             and not any(counts.values()))
    return {
        "board": path.name,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "counts": counts,
        "duplicate_route_ids": duplicates,
        "netclass": {"ok": netclass[0], "detail": netclass[1], "items": small},
        "corridor": {"applicable": tracks is not None, "tracks": tracks, "vias": vias},
        "zone_outlines": laid,
        "unqualified_via_pad": same + foreign,
        "screen_clear": clear,
        "release_authority": False,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("boards", nargs="*", type=Path, help="defaults to the six routed references")
    parser.add_argument("--json", action="store_true", help="include every issue and native ID")
    args = parser.parse_args(argv)
    boards = args.boards or [
        ROOT / "beta" / name / "candidate" / f"{name}-candidate.kicad_pcb"
        for name in STANDARD_MAIN_BOARDS
    ]
    results = []
    for path in boards:
        try:
            results.append(review(path))
        except Exception as exc:
            results.append(dict(board=path.name, screen_clear=False, release_authority=False,
                                error=f"{type(exc).__name__}: {exc}"))
    if args.json:
        print(json.dumps(results, indent=2))
    else:
        for result in results:
            state = "CLEAR" if result["screen_clear"] else "HOLD"
            print(state, result["board"], result.get("counts", result.get("error")))
    return int(not all(result["screen_clear"] for result in results))


if __name__ == "__main__":
    sys.exit(main())
