# Dense placement with pin-level feedback

Run from the KiCad-enabled Python environment in this checkout with `PYTHONPATH=src`.
The direct control surface is `python3 -m cec_pipeline.dense_pack`. It needs
KiCad's matching `pcbnew`/CLI and Shapely 2. The solver takes board/intent paths;
it has no board names, reference designators, design coordinates or project-specific
component ratings built in.

| Operation | Result |
|---|---|
| `templates BOARD children.json` | Enumerate explicit rigid/flexible member poses: rows, grids, offsets, quadrant allocation, symmetric arrangements, and named owner-pin anchors. Moving package origins does not mirror pin numbering. |
| `relationships BOARD children.json` | Report physical pin gaps, supply **and** return, cross-side transfers, inferred vs explicit ownership, and inherited failures. |
| `profile BOARD branches.json --children children.json --out before.json` | Inspect pad escape cones, via and drill geometry, permitted reference, and shared same-face 45° corridors with class dimensions read from the project. Children are optional. |
| `apply BOARD operation.json --directory NEW_PROJECT` | Materialize declared poses or search a bounded grid near named targets; run native DRC/refill/parity and emit poses, hashes, opens and errors. Refuses stale input, existing output, implicit flips and boards with tracks or pours. Use the bulk-edit transaction API for routed boards. |
| `compare before.json after.json` | Veto losses in protected corridors, pin escapes or qualified child relationships. A negative bounded search is not proof of infeasibility; a positive one is not a complete routed connection. |
| `rank campaign.json` | Compare complete matched-board alternatives in their registered assembly frames; fresh native DRC on exact boards, Pareto-style electrical veto before shared footprint area, explicit pending mechanical and routing gates. |

To apply a `templates` result, use `{"source_sha256":"…","operation":"template","poses":…}`
with its returned poses from the default **native XY frame** (angles in the returned
mathematical convention). `repair` instead takes `refs`, optional per-ref
`targets`, `grid_mm`, `radius_mm`, `rotations_deg` and `external_guards`.
External guards are source-registered native XY rectangles with `bounds_mm`,
`faces`, `margin_mm` and `reason`; use only on the faces actually sharing the
obstacle's Z interval. Never replace a fresh closed-stack/plug/grip check with
a projection. Front/back courtyards, pad support, opposing pin tails, native
footprint restrictions and board cutouts remain independent obstacles.

Use explicit role declarations per source-to-sink branch, not one weight per
net: an input can share a net with a high-current shunt terminal without being
allowed to share its force copper. For a DC branch specify the process class,
minimum width, allowed layers and via budget; current split, thermal and voltage
drop remain outstanding until measured on actual copper. For memory, clocks
and crystals require the intended reference, via budget and actual child pins.
Differential pair legs must refer to one another. The finite guide search is
not a coupled impedance solver. Do not infer SI from nominal clock frequency.

Keep the before and after profiles, native geometry, user-owned intent, mating
poses and case/optical receipts separately. Promote only after existing routed,
electrical, current, thermal, DFM and mechanical gates. A missing fill cannot
establish a valid return plane. The package does not submit fabrication jobs.

Synthetic tests: `PYTHONPATH=src python3 -m unittest discover -s tests/dense_pack`.
Set `CEC_DENSE_EVIDENCE_DIR` to the optional campaign directory containing
`child-evidence/` to include the source-bound native-data regressions.
The sibling `dense-placement-examples/` contains real branch and child contracts;
references and numerical screening targets are design input, not embedded policy.
The optional plated-entry observer checks a wide nominal DC connection to
its own two plated terminals. It removes the physical drill void from the copper
and checks overlap with each annulus. Foreign drills, unplated holes, tabs,
clearances, previously reserved signal corridors and other copper remain
obstacles. A geometric witness grants no current rating.
