---
name: pcb-signal-integrity
description: Plan, route and measure KiCad high-speed digital buses and differential pairs, including BGA escape, DDR byte lanes, PCIe, forwarded-clock camera or converter buses, package delay, coupling and return paths.
---

# Route and measure a timing group

1. Inspect the native board with `board_inspect` and `hf_stack`. If the board has no saved physical stack, identify the missing stack. An explicitly supplied layer-depth and section model can support a labeled timing estimate. The ADC walkthrough uses that model. Collect the stack, via process, pad map, desired Z0/Zdiff, driver/receiver direction and group timing limits. Pin the applicable packages, pin-specific delay bounds, connectors and source strobes. Mark missing inputs in the result.
2. Use `bga_breakout` for escape and `hf_synthesize` to derive section geometry and delay. Use `bus_plan` with routed pad endpoints, section velocities and source/sink delay intervals. Use `lane_groups` for directional lanes against their forwarded clock. Use `differential_chain` for a differential channel that changes net names at known series parts.
3. Group adjacent same-direction lanes on a shared spine. Specify allowed lane order, pitch, reference plane and tuning windows. Use `bus_geometry` and `bus_spine` on a native candidate, or `bus_allocate` for delay correction. Use `hf_return_cap` and `hf_fold` for tangent corrections with an explicit inner radius and spacing. Preserve the return path at layer changes. For a work-in-progress spine with outstanding DRC findings set `drc: true` and `keep_draft: true`, then use `bulk_checkpoint` during a larger reroute.
4. Remeasure the saved candidate on the same stack and endpoints. Use `hf_geometry` for coupled coverage, gap variation and folded returns, `hf_audit` for reference copper, `route_bends` for actual tangent discontinuities, and `bus_plan` or `lane_groups` for residual skew. Check native DRC on the same revision. Record missing return planes, unmeasured paths, unmodeled packages and speed margins separately.

Run the [four-channel ADC walkthrough](../../../docs/pcb-agent-toolkit.md#try-a-forwarded-clock-bus) for concrete profiles. See the [timing](../../../docs/bus-timing.md), [BGA](../../../docs/bga-breakout.md), [field model](../../../docs/hf-channel.md) and [lane grouping](../../../docs/lane-groups.md) references for file formats.
