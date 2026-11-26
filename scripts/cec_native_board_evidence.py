"""Read-only native board measurements and explicit container transport context.

No placement search, routing campaign, board writer or selection loop lives here.
"""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ["docker", "compose", "-f", str(ROOT / "docker" / "compose.yaml")]
CONTAINER_ROOT = "/workspace"


def source_board(board):
    """Resolve the current source through the actual source-policy loader."""
    import cec_synth_pipeline
    try:
        path = cec_synth_pipeline.Config.load(board).pcb
    except (FileNotFoundError, ValueError):
        return None
    return path if path and Path(path).is_file() else None


def fem_advisory(routed, board):
    """Tier 3.5 (README §8): analytic electrothermal FEM on the routed+POURED candidate --
    cec_synth_pipeline.electrothermal_solve (IPC Picard: J -> T -> rho(T), per-net parallel
    cross-section incl. the new pours, via split, shunt I^2R) + physics_gates.
    ADVISORY ONLY until the AM-04 PR-two debt fix (segment-sum cross_mm2 is ~5x optimistic
    on lanes): max_T / flags go into the record + dashboard + Pareto axes, NEVER into
    gates_pass. Fail-safe: any error costs the fields, not the round."""
    try:
        import cec_synth_pipeline as sp
        cfg = sp.Config.load(board)
        res = sp.electrothermal_solve(routed, cfg)
        flags = sp.physics_gates(res, cfg)
        return {"max_T": round(res.max_T, 1), "max_dT": round(res.max_dT, 1),
                "fem_ambient": res.ambient, "fem_calibration": res.calibration,
                "n_fem_flags": len(flags),
                "fem_flags": [{"name": f.name, "where": str(f.where), "conf": f.conf}
                              for f in flags[:8]]}
    except Exception as e:                                       # noqa: BLE001
        return {"fem_error": f"{type(e).__name__}: {e}"}

def measure_board(routed, board):
    """Full in-container measurement of an already-routed+poured board, WITHOUT writing a corpus/
    DecisionLog entry: cec_score Metrics (gates/drc/unconnected + the Pareto axes length/vias/tracks/
    plane_signal_mm) + the FEM advisory (max_T/max_dT/n_fem_flags) + the deterministic pour facts (F.Cu
    sense-pour islands/area/foreign_cross/components, the same computation as cec_fullstack.pour_facts).
    Used to RE-MEASURE the staggered board so its record describes the board it SHIPS, not the pre-stagger
    one (re-audit 2026-06-14: the layer-stagger rescore was pour-blind and only 5 fields, so gates_pass
    could be laundered and the Pareto axes/objective were stale). Returns a flat dict of the score+fem
    fields plus a nested 'facts' (the pour_facts shape). Runs in-container (pcbnew/kicad-cli/FEM)."""
    import cec_score
    import pcbnew
    m = cec_score.score(routed)
    out = {"gates_pass": bool(m.gates_pass), "kelvin_ok": bool(m.kelvin_ok),
           "diffpair_ok": bool(m.diffpair_ok), "drc": m.drc, "unconnected": m.unconnected,
           "length": round(m.length, 2), "vias": m.vias, "tracks": m.tracks,
           "plane_signal_mm": round(getattr(m, "plane_signal_mm", 0.0), 3),
           # the PLAIN worker objective of the staggered board -> the adopting rec's objective_base, so the
           # gate-gated objective_v2 (and the EI-02 objective_base A/B credit) reflect the SHIPPED board, not
           # the pre-stagger one (re-audit MEDIUM: objective_base was left stale).
           "objective": round(cec_score.objective(m), 2)}
    out.update(fem_advisory(routed, board))                       # max_T/max_dT/n_fem_flags (advisory)
    b = pcbnew.LoadBoard(routed)
    Z = {}
    for z in b.Zones():
        nn = z.GetNetname()
        if not (nn.endswith("_HI") or nn.endswith("_LO")) or not z.IsOnLayer(pcbnew.F_Cu):
            continue
        try:
            spl = z.GetFilledPolysList(pcbnew.F_Cu); isl = spl.OutlineCount(); ar = spl.Area() / 1e12
        except Exception:                                        # noqa: BLE001
            isl, ar = -1, -1.0
        bb = z.GetBoundingBox()
        Z[nn] = {"islands": isl, "area_mm2": round(ar, 2), "foreign_cross": 0,
                 "_bb": [bb.GetLeft(), bb.GetTop(), bb.GetRight(), bb.GetBottom()]}
    for t in b.GetTracks():
        if t.GetClass() != "PCB_TRACK" or t.GetLayer() != pcbnew.F_Cu:
            continue
        tn, s, e = t.GetNetname(), t.GetStart(), t.GetEnd()
        for nn, z in Z.items():
            if tn == nn or tn.endswith("GND"):
                continue
            l, tp, r, bm = z["_bb"]
            if min(s.x, e.x) <= r and max(s.x, e.x) >= l and min(s.y, e.y) <= bm and max(s.y, e.y) >= tp:
                z["foreign_cross"] += 1
    comp = cec_score.sense_pour_components(routed)
    for nn in Z:
        Z[nn]["components"] = comp.get(nn)
    out["facts"] = {nn: {k: v for k, v in z.items() if k != "_bb"} for nn, z in Z.items()}
    return out
