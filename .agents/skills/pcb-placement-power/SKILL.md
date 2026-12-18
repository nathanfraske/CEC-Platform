---
name: pcb-placement-power
description: Place capacitor grids, align in-line passives, preserve short supply and return paths, plan dense pad escapes, and evaluate power-plane, stitching or current-carrying vias on a native KiCad board.
---

# Organize components around their electrical connections

For routed power and return fields run [`copper_refine`](../../../docs/local-copper.md) after checking intent. Inspect the filled copper near short pad or via feeds, missing corners, and split fields with only one contact. Check the via on every layer. Compare supply and return paths and preserve thermal reliefs, clearance, Kelvin taps and deliberate current sharing before selecting an edit.

Use `board_intent` to check the actual pickup, force contacts, placement spans and return terminals. Supply closed operating circuits and evaluate each mode through `bulk_receive` or `board_thermal`. Check physical continuity, unassessed limits, mesh sensitivity and the energy balance before quoting temperatures. See [design intent](../../../docs/pcb-intent.md).

Read `board_inspect`, the actual pad map and the placement or power intent before changing positions. Associate each decoupler with its IC supply and return pins. For passives in a signal chain specify the ordered component row and the allowed perpendicular offset. Keep die-adjacent bypass parts, regulator hot loops and signal-chain rows distinct where their routing requires it.

Use `placement_relationships` and `placement_templates` for owner-relative grids, side and escape geometry. Measure `passive_rows` before and after. Use `placement_profile` and `placement_compare` to find lost channels. `placement_apply` can materialize templates on unrouted boards. On an existing routed board, use `bulk_open` or `bulk_apply` for coordinated moves, copper rip-up and reroute, then checkpoint the whole change.

For power and return fields, bind the native board hash to real source and sink pads, load current, stack, copper and via assumptions. Use `via_graph` on a supported stack, `via_plan` with an appropriate reference field and `via_fill_compare` for changes outside the allowed windows. Refill and recheck candidate planes. Report the load case, change in supply/return distance and any timing, current, thermal or clearances still unmeasured.

See [dense placement](../../../docs/dense-placement.md) and [via placement](../../../docs/via-placement.md) for profiles and model limits.

Reserve short local supply and return paths for bypass and high-`di/dt` loops before placing flexible feeder and ordinary I/O routes. Use the [route-role pressure model](../../../experiments/route-ranker/README.md#use-electrical-feedback-and-route-priorities) with an explicit current and voltage budget for feeder detours. Compare local mounting-loop impedance and preserve Kelvin and constrained-current paths.

Use `board_thermal` with named simultaneous load modes or attach `thermal_modes` to `bulk_receive`. Check every declared terminal, required filled-pour connection and neck. Review mesh loss, equivalent drop, hotspot region and the signed energy ledger before quoting any rise. For the ATX TB2 local study, run `elmer_coupon` with `variant: compare` and check the peak rise, clamp assumptions, material areas, heat balance and both refinements. Keep package and enclosure temperatures separate. See [repeatable PCB review](../../../docs/pcb-review.md).

For high-current plane banks, follow `mesh_follow_up` with [board_thermal_mesh](../../../docs/thermal-mesh.md). Bind the exact compiled intent and nominal wall thickness. Check saved-fill boundaries, drilled continuity, terminal work, heat rejection, raw maxima and sensitivity to mesh placement. Keep failed limits and independent receiving holds in force.
