---
name: pcb-bulk-edit
description: Make large coordinated changes to an existing KiCad board, including routed boards, component relocation, bus or plane rebuilds, candidate branching, rollback, and resumable private layout edits.
---

# Change a routed board

For duplicate branches or interrupted pours, read [`copper_refine`](../../../docs/local-copper.md) and the local copper report. Verify anchors, net roles and via contacts across the stack. An explicit digest-bound batch can stage a private candidate. Compare the regenerated copper and check the whole checkpoint after the edit.

Run `board_intent` first. Keep the captured policy and design files with the project. Use routing plan priorities and ownership to choose changes, save intermediate edits privately and confirm each proposed improvement with `bulk_trial`. Only opt-in signal tips are eligible for automatic trim under a design profile. See [design intent](../../../docs/pcb-intent.md).

1. Use `cec-board.bulk_begin` with `board` and `intent`. Supply `expected_sha256` when the user pins an exact design. Record the session and revision. Review the listed external library or model dependencies. Add project-local inputs with `extra_files` when needed.
2. Use `bulk_open` to obtain a writable native project. It can be edited in KiCad or by a board generator, native router or script. Use `bulk_checkpoint` with the working board, session, current `expected_revision` and intent after each coherent change. An incomplete rip-up, reroute or layer migration is a valid checkpoint. With `replace_family: true` the revision also captures revised schematic hierarchy, project rules or library tables.
3. For explicit placements and copper operations, use `bulk_apply` with an `operations` JSON file, the current expected revision and intent. It atomically handles long files. Example operation: `{"kind":"remove_copper","uuids":["<native track UUID>"]}`. Use `board_objects` with exact nets, references or object kinds to obtain the UUIDs and coordinates. Use actual native UUIDs and integer nm. The [operation reference](../../../docs/agentic-bulk-edits.md) lists poses, group transforms, routes, vias and zones. Whole-project edits via `bulk_open` also support features outside the typed vocabulary.
4. Reopen any revision with `bulk_open`. Use `bulk_sessions` and `bulk_history` after an interruption. To resume an older alternative, use `bulk_restore` with the current expected head and the desired saved revision. Intervening revisions stay readable. On a stale-head error inspect history before replaying an edit.
5. At an electrical review boundary use `bulk_receive` with the chosen revision. It refills an independent copy, runs DRC, counts native opens and checks available schematic parity/ERC. Review `bends.json` for abrupt junctions on nets whose tracks, arcs or vias changed since intake. Evaluate project timing, power, fit and fab requirements on that same candidate. Report both the committed source hash and the received copper hash when refill changes it.

Review the automatic whole-board `route-craft.json` from `bulk_receive` even when DRC is clean. A route that steps sideways then reverses into a diagonal is a backtrack, even if its individual turns are 45° and 90°. Replace an unnecessary jog with a direct, same-width straight-to-45° join when the saved copper has clearance and both end contacts and any branches remain intact. Don't remove a detour needed for clearance, current capacity, or controlled routing. Refill and check the new revision; treat an incomplete craft report as unverified.

For a lower-speed route cleanup, run `route_manhattan_audit` with an explicit project net selection. Use its long-trunk findings to review orthogonal alternatives before editing copper. See the [low-speed routing audit](../../../docs/low-speed-routing-audit.md) for the geometry checks and CLI fallback.

Review `trace_overshoot_stub` in the same `route-craft.json` for connected trace tails beyond a tee. The report identifies the track, the junction, the tip and the exposed length. Before trimming, verify the copper serves no layout or circuit function and rerun the affected native and electrical checks.

Inspect `trace_loops` in the whole-board `route-craft.json` for same-net paths that separate and rejoin. Use the planar pocket bounds and trace UUIDs or the cross-layer barrel and foil witnesses to locate each loop. Check terminal taps, current distribution, Kelvin sense, shielding, timing, and nearby return paths before retiring an arm. Use `fab_margins` with `pour_layers` for traces covered by pours. Refill and independently receive any edits.

Use `cec-bulk.edit_begin` and its matching `edit_*` family for CEC's registered product campaigns with independent physics and assembly receivers. Keep each session on its originating service. For CLI equivalents see the [toolkit guide](../../../docs/pcb-agent-toolkit.md).

Run `bulk_receive` before editing and again before handoff. Inspect `review_scope` and `repair_queue`. Use `bulk_trial` to compare a proposed route with the current session head. Use `bulk_trim_stub` with a specific queue ID for a verified disposable tip. Confirm `accepted` and the new revision before continuing. Preserve the reports for rejected proposals. See [repeatable PCB review](../../../docs/pcb-review.md).
