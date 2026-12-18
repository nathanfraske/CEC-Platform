---
name: pcb-signal-integrity
description: Plan, route and measure KiCad high-speed signals, buses and differential pairs, including curved fanouts, pad and via departures, branch topology, BGA escape, DDR, PCIe, forwarded clocks, package delay, coupling and return paths.
---

# Route and measure a timing group

Start with `board_intent`. Inspect pair membership, contact identities, foil choices, return anchors and via budgets. Recheck the saved reference islands through `bulk_receive`. Measure the actual electrical path separately for timing and coupling. See [design intent](../../../docs/pcb-intent.md).

For length tuning inspect the [same-net fold screen](../../../docs/bus-timing.md#check-self-coupling-in-folds) in `bus_plan` before and after editing. Supply the actual section geometry, edge rates and terminations. Compare the data, strobe and both legs of each pair. Check the gap on the exported copper even when the DRC engine treats both edges as one net. Resolve plane slots, dense meanders, narrow gaps and unstable meshes before accepting a timing claim. Prefer a wider single detour or extra pitch where the coupled solution erases useful delay.

1. Inspect the native board with `board_inspect` and `hf_stack`. If the board has no saved physical stack, identify the missing stack. An explicitly supplied layer-depth and section model can support a labeled timing estimate. The ADC walkthrough uses that model. Collect the stack, via process, pad map, desired Z0/Zdiff, driver/receiver direction and group timing limits. Pin the applicable packages, pin-specific delay bounds, connectors and source strobes. Mark missing inputs in the result.
2. Use `bga_breakout` for escape and `hf_synthesize` to derive section geometry and delay. Use `bus_plan` with routed pad endpoints, section velocities and source/sink delay intervals. Use `lane_groups` for directional lanes against their forwarded clock. Use `differential_chain` for a differential channel that changes net names at known series parts.
3. Inspect the candidate with `route_bends` before changing a sharp turn. Its `bends.json` measures free two-leg turns and, separately, same-layer departures at pads, vias and branches. Trace each branch to its endpoints in the schematic. Check the driver, loads, termination and any required fly-by order. For a bypass supply, identify the supply pin, capacitor and return pin.
4. Use `hf_corner` to trim two straights and fit a tangent native KiCad arc. Leave room for neighboring bends and keep the original contact points fixed. Group a bus on one spine using `bus_geometry` and `bus_spine`. Supply both conductors of a differential bend to `hf_corner` together to generate concentric offsets of the same centerline. Choose a radius that fits the inner conductor, edge clearance and return plane. Use `bus_allocate`, `hf_fold` or `hf_return_cap` in the permitted tuning windows. The [curved routing procedure](../../../docs/hf-channel.md#curved-fanouts-and-branches) includes a runnable profile and branch checks.
5. For a fork, follow the interface topology. Use `route_junction_repair` on confirmed branches to open acute sectors with tangent copper. Select the nets and give the search its allowable arm length change. Inspect the per-arm changes and the separate native DRC results before using the candidate. Keep a point-to-point channel continuous through its series parts. For a permitted tee, shorten the stub against the fastest edge and place the specified termination. For a bypass, shorten the complete current loop and check available copper width. Preserve adjacent return paths at layer changes. A work-in-progress spine can use `drc: true` and `keep_draft: true`. Save useful intermediate revisions with `bulk_checkpoint`.
6. On the saved, filled candidate rerun `route_bends` with `baseline_board` set to the board before the edit. It audits every changed track, arc or via net alongside any explicitly selected nets, including neighboring traces moved for clearance. `bulk_receive` includes this audit against the session baseline. Check `hf_geometry` (coupled coverage, gap and folds), `hf_audit` (section impedance and reference copper), and `bus_plan` or `lane_groups` (package-inclusive flight time and skew). Run native DRC and compare connectivity with the baseline. Record remaining discontinuities, reference gaps, unmodeled launches and outstanding speed margins.

When two arms leave a pad, via or tee toward the same corridor, run `route_bends` with `fork_overlap: true`. Inspect each arm's native UUIDs, contact intervals, and downstream crossings in `fork-overlap.json`. Ordinary finite-width traces share some copper around their root. Measure the shared span and check where the two arms separate or rejoin before moving a branch. [Fork audit and example](../../../docs/hf-channel.md#follow-a-branch-beyond-its-root)

## Check return copper at layer transitions

After saving the filled board, pass `return_profile` to `fab_margins` or run `python -m cec_toolkit.return_paths BOARD PROFILE --output return-paths.json` in the toolkit Python environment. Assign the actual reference foils for each selected routing layer. Include both foils when the specified impedance section relies on both. A layer string means `GND`. Use `{"layer":"In3.Cu","net":"VCCO"}` when the design explicitly uses a power reference. Set the reach and launch window from the interface, topology and fabrication geometry. The following dimensions illustrate a project review profile in millimetres.

```json
{
  "net_pattern": "^PORT_(TX|RX)",
  "references": {"F.Cu": ["In1.Cu"], "In2.Cu": ["In1.Cu", "In3.Cu"]},
  "max_via_distance_mm": 1.5,
  "launch_window_mm": 1.8,
  "min_launch_mm": 0.08,
  "min_contact_mm2": 0.0001
}
```

Inspect the native signal-via UUID, the launch copper component and the candidate stitch lands on each foil. `no_local_copper_path` means the measured launch components could not be connected through saved fill and contacted nearby barrels within the review window. A via can be close and still land on a different island. Resolve missing fill or reference mappings, then check pad-only launches and cross-net returns with the actual connector, package or stitching-capacitor model. Run `hf_audit` on the full traces and verify pair launch symmetry, stubs and impedance with the selected stack and process. [TI high-speed layout guide, §§2.4 and 3.6–3.9](https://www.ti.com/lit/an/spraar7j/spraar7j.pdf) · [AMD UG483, Differential Vias](https://docs.amd.com/api/khub/documents/6L8DUUei7ZCE78qwQafC3A/content) · [JLCPCB controlled-impedance stackups](https://jlcpcb.com/impedance)

Run the [four-channel ADC walkthrough](../../../docs/pcb-agent-toolkit.md#try-a-forwarded-clock-bus) for concrete profiles. See the [timing](../../../docs/bus-timing.md), [BGA](../../../docs/bga-breakout.md), [field model](../../../docs/hf-channel.md) and [lane grouping](../../../docs/lane-groups.md) references for file formats.

## Compare native alternatives

Use the [route suite](../../../experiments/route-ranker/README.md#compare-candidates-from-any-kicad-project) to rank plausible copper from private snapshots. Set the exact nets, useful route window and declared geometry limits. Use the deterministic score alongside optional learned weights. Request native DRC against the full board or a named revision, then attach the relevant timing, impedance and return reports to the selected candidate.

For fast-edge clocks, matched buses or controlled-impedance paths, declare the [SI bend policy](../../../experiments/route-ranker/README.md#high-speed-joins) and include the joins to existing copper within the review window. Check exact tangent turns and radius on the routed copy. Review actual branch topology and multi-foil via returns with their native tools.

Use the [electrical feedback and route priorities](../../../experiments/route-ranker/README.md#use-electrical-feedback-and-route-priorities) when alternatives differ in impedance, skew, coupled aggressor length, transition parasitics or shielding. Supply a characterized circuit equivalent and validate native return copper and contact geometry at that same board hash. When the candidates fail before ranking, expand the geometry library and rerun the same gates.

Use the [readability rubric](../../../experiments/route-ranker/README.md#compare-routing-readability) with the actual byte, pair, or bus membership and a fixed viewport. Review steady pitch and companion routing after timing, clearance, and return checks. A compensated length adjustment can deserve its own small tuning window.

Set each controlled section's width and pair gap from its physical return stack. Review `same_foil_width_steps` from the native SI screen. Give any BGA neck-down, pad launch or deliberate width transition a named window and record its length, geometry and modeled impedance. Keep paired transitions symmetric where the topology permits. A change of routing foil can require a different width for the same target impedance. [TI high-speed layout guide](https://www.ti.com/lit/an/spraar7j/spraar7j.pdf) · [AMD 7 Series PCB Design Guide](https://docs.amd.com/api/khub/documents/6L8DUUei7ZCE78qwQafC3A/content)

Declare reference foils in the project profile. Run `bulk_receive` after plane and stitch changes even if signal UUIDs are unchanged. Review `return-paths.json` for local transfers and projected gaps. Rebuild any electrical model whose board digest changes on refill and inspect interval extrema and unmodeled width steps. See [repeatable PCB review](../../../docs/pcb-review.md).
