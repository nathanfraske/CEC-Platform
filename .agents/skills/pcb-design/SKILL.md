---
name: pcb-design
description: Start or inspect a native KiCad design, work on schematics and connectivity, audit fabrication margins, export a BOM, render the board and produce Gerbers, drill and placement files using the repository PCB tools.
---

# Work from native design files

Run `board_intent` on the exact PCB. Review the terminal inventory, product policy, exclusions and unassigned nets. Capture its design profile with `bulk_begin` and verify the same scope and hashes on `bulk_receive`. See [design intent](../../../docs/pcb-intent.md).

For critical return paths, [declare the receiver and source ground pads](../../../docs/pcb-return-loops.md). Use `board_return_loops` to inspect saved fills. Compare the ordered barrels across meshes and keep missing launch geometry or unstable results unqualified.

Locate the project root, root schematic, board, rules, libraries and current candidate. Keep generated outputs in the returned run directory. Run `node scripts/cec-mcp-host.mjs board doctor` when starting on an unfamiliar machine. Use the [toolkit guide](../../../docs/pcb-agent-toolkit.md) for setup or a CLI fallback.

- For existing schematics use `cec-schematic` for wire, overlap and hierarchy checks or guarded readability edits. For electrical changes edit the native schematic and compare the new `schematic_netlist`, `schematic_erc` results and intent. Use `schematic_bom` for actual fields and quantities.
- For PCB changes use `board_inspect` on the source. Route existing designs through the [bulk editing workflow](../pcb-bulk-edit/SKILL.md), then run `board_drc` on the selected board or `bulk_receive` on a private revision. Track remaining opens and design-rule findings separately.
- Use `board_render` or `board_step` for assembly review. For requested fabrication deliverables use `board_gerbers`, `board_drill` and `board_positions` on the same reviewed revision. Identify assumptions about footprints, stack, assembly access and models.
- For a CEC registered product use its ground-truth specification and product receivers as described in the toolkit guide. Keep design outputs attributable to the specific board or schematic that generated them.

## Drill and via manufacturing margins

Run `fab_margins` on the exact candidate with saved zone fills. The [fabrication review](../../../docs/fabrication-margins.md) lists the inputs, process references and checks to rerun after a repair. To run the JLCPCB mechanical through-drill portion directly, use KiCad's Python with Shapely 2 and the repository's signal-integrity dependencies.

For redundant copper from a router import or additive pour pass, pass `pour_layers` to `fab_margins`. Review full-width coverage by connected, same-net saved fill and inspect small components for real pad or barrel contacts. When retiring a covered stroke, refill and verify the copper, via lands and native connectivity on the receiving revision.

```sh
python3 scripts/cec_drill_margin.py BOARD.kicad_pcb --reserve-mm 0.05 --json RESULTS.json
```

- Sort by margin to the supplier floor, then group by bore UUID and layer before planning edits. Each drill-to-copper witness uses the physical bore edge, including on inner layers where KiCad removes its unused land. Drill web covers same-net pairs. The report shows same-net exclusions for plated electrical copper and places any bounds that straddle a floor in a separate status. Confirm complete native coverage before comparing runs. [KiCad PCB editor manual](https://docs.kicad.org/10.0/en/pcbnew/pcbnew.html#_via_annular_rings)
- JLCPCB specifies 0.20 mm from via bores to foreign inner copper or tracks and 0.30 mm from component PTH bores to inner copper. Outer PTH and other unspecified foil cases are separate engineering screens. The additional 0.05 mm default is a tunable design reserve. Use the published process and the order-specific CAM confirmation to resolve supplier and process questions. [JLCPCB rigid PCB capabilities](https://jlcpcb.com/capabilities/pcb-capabilities)
- Review every SMD paste land intercepted by a via bore. Check the selected solder face, both native fill and cap flags, and the production drawing or drill map. Confirm filled and plated-over via intent and allowable drill sizes with the supplier, including any small-via cost option. [JLCPCB via covering guide](https://jlcpcb.com/help/article/pcb-via-covering), [IPC-4761 via protection guide](https://www.ipc.org/TOC/IPC-4761.pdf)
- Refill on the private board revision after layout changes and rerun the audit, native DRC and affected timing, impedance and return-path checks. Confirm special drill stacks, backdrill and vendor waivers separately. Use `--fail-below-floor` to distinguish confirmed below-floor witnesses from an incomplete audit in a scripted check.

Look for project `pcb-review-profile.json`, `pour-fill-profile.json` and `return-profile.json` during intake. Read both native and engineering results from `bulk_receive`. Report unassessed roles, the unfiltered fabrication inventory and the remaining repair sites. See [repeatable PCB review](../../../docs/pcb-review.md).
