---
name: pcb-placement-power
description: Place capacitor grids, align in-line passives, preserve short supply and return paths, plan dense pad escapes, and evaluate power-plane, stitching or current-carrying vias on a native KiCad board.
---

# Organize components around their electrical connections

Read `board_inspect`, the actual pad map and the placement or power intent before changing positions. Associate each decoupler with its IC supply and return pins. For passives in a signal chain specify the ordered component row and the allowed perpendicular offset. Keep die-adjacent bypass parts, regulator hot loops and signal-chain rows distinct where their routing requires it.

Use `placement_relationships` and `placement_templates` for owner-relative grids, side and escape geometry. Measure `passive_rows` before and after. Use `placement_profile` and `placement_compare` to find lost channels. `placement_apply` can materialize templates on unrouted boards. On an existing routed board, use `bulk_open` or `bulk_apply` for coordinated moves, copper rip-up and reroute, then checkpoint the whole change.

For power and return fields, bind the native board hash to real source and sink pads, load current, stack, copper and via assumptions. Use `via_graph` on a supported stack, `via_plan` with an appropriate reference field and `via_fill_compare` for changes outside the allowed windows. Refill and recheck candidate planes. Report the load case, change in supply/return distance and any timing, current, thermal or clearances still unmeasured.

See [dense placement](../../../docs/dense-placement.md) and [via placement](../../../docs/via-placement.md) for profiles and model limits.
