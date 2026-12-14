# Fabrication margins on routed boards

Choose the build from the supplier stackup and process data. Record finished thickness, copper weights, impedance geometry and tolerance, drill types, fill and cap treatment, soldermask color, surface finish and edge-plating breaks. Use the actual finished hole and finished land dimensions. JLCPCB lists different rules for standard drilling, POFV, HDI and backdrill. [JLCPCB rigid fabrication capabilities](https://jlcpcb.com/capabilities/pcb-capabilities) · [JLCPCB impedance stacks](https://jlcpcb.com/impedance) · [JLCPCB edge plating](https://jlcpcb.com/help/article/pcb-design-instructions-for-edge-plating)

## Run the native checks

Use the selected private revision and save its zone fills. Run native `board_drc` and `fab_margins` on that exact file. Pass the routing-layer reference map for designs with impedance-controlled transitions.

```sh
node scripts/cec-mcp-host.mjs board describe fab_margins
node scripts/cec-mcp-host.mjs board run fab_margins --json '{"board":"module/board.kicad_pcb","reserve_mm":0.05,"pad_plating_review_mm":0.20,"return_profile":"profiles/returns.json"}'
```

Read `complete` and `incomplete_checks` before using a result. A bad saved ring makes the entire affected net and foil unverified. Inspect `unverified_fields` on that layer of the pour-copper report for the zone UUID, outline and diagnostic location. No track on that field receives redundancy credit. The drill and other unaffected reports remain available. Completed checks can still contain violations.

Each report contains the board SHA-256. The drill check reports individual bore/copper features by UUID and foil. Start with below-floor bore groups and check the underlying coordinates before rerouting. Violation witnesses can repeat the same physical bore across foils or copper features. Review the extra reserve after resolving supplier-floor findings. Tracks, actual via lands, present plane fills and drill barrel span all matter when selecting a new seat.

The return check uses filled copper at the actual incoming and outgoing signal foils. Include both reference faces where the designed impedance section uses both. Review `missing_layer_mapping`, incomplete launch evidence, and local paths that lack a bonded stitch within the project reach. For a repair, measure board clearance at the stitch, verify contact with the right foil components, and rerun impedance and timing for the pair or bus. Use a package, connector or field model for transitions that need a different reference net, a component-only landing or a stub-loss estimate. [TI high-speed layout guide](https://www.ti.com/lit/an/spraar7j/spraar7j.pdf) · [AMD 7 Series PCB design guide](https://docs.amd.com/v/u/en-US/ug483_7Series_PCB)

Set `"pour_layers":["F.Cu","B.Cu"]` to inspect fully covered route strokes and filled components on those foils. Coverage requires the complete track width and both ends inside one connected same-net filled component, accounting for voids and thermal relief. The component report includes real track, pad and via-land overlaps. Use these observations to plan edits. Refill and compare the copper and connectivity after retiring a stroke, since its removal can affect via flashing or the subsequent fill.

## Check lands against plated holes

`fab_margins` writes `pad_plating.json`. Native `bulk_receive` writes the same evidence to `pad-plating.json`. Set `pad_plating_review_mm` in the request or at the top of `pcb-review-profile.json`. The default 0.20 mm is a proximity screen. Set it to zero to retain only contacts and uncertain separations. The setting leaves supplier limits and native DRC unchanged.

On each outer face, the screen compares flashed SMD and connector lands with through vias and component plated holes, including same-net pairs and rotated slots. Candidates come from the physical footprints of the bore, outer copper and native pad apertures within the review margin. For each candidate the tool includes local mask and paste drawings and separate stencil pads that intersect the feature. It retains their UUIDs and measures each opening separately. An unrelated extension of a large shared graphic cannot make remote components physical neighbors.

| Evidence | Interpretation |
| --- | --- |
| `bore.gap_mm`, `outer_land.gap_mm` | Signed separation from SMD copper to the drill capsule and to the nominal, unpunched outer land. Unflashed copper has no outer-land value. Positive means separated, zero means tangent on analytic shapes, negative means overlap. |
| `bore.center_inset_mm`, `bore.containment_mm` | Center inset and least remaining enclosure of the bore on the SMD land. Positive is inside. A partly intercepted bore can have its center on either side of the land edge. |
| `mask_web`, `mask_to_bore`, `paste_to_bore`, `paste_to_outer`, `paste_to_mask` | Closest nominal aperture gaps in mm. A null field means there was no measured pair. Check `unresolved` and the actual plotted films. |
| `filled_and_capped`, `review_required` | Native finish settings record design intent. An edge crossing stays in review even with both settings. A same-net bore with positive enclosure and both finishes remains in the report without a repair action. An internally tangent bore has zero enclosure and needs review. |
| `zone_support` | `saved_fill_across_witness` requires one saved same-net contour to cover a disk spanning the nearest outer-land gap with an extra 1 µm guard. Holes and fracture bridges can prevent this proof. Check the remaining joint separately for narrow copper, actual endpoints, current and heat. |

For example, a 0.50 mm bore centered 0.05 mm outside a straight pad edge has a signed gap of −0.20 mm. Treat `via_bore_crosses_land` separately from a via land that extends onto the pad while its entire bore stays outside. A plated slot can also have a 0.10 mm copper gap, a 0.30 mm mask web and a 0.60 mm bore gap at the same site.

Circles, ovals, rectangles, roundrects and drilled slots use analytic cores and radii. For convex shapes negative gap is the minimum translation needed to separate the nominal outlines. Custom shapes and expanded rectangular apertures use native polygons with a 0.00025 mm chord setting. A polygon intersection may provide only a penetration lower bound. Inspect `basis`, `error_mm` and `uncertain` rows near tangencies. Unsupported drill construction, stale fill needed for a witness, invalid geometry or an exhausted pair budget keep that inspection incomplete. No value models drill wander, plating buildup, solder wicking or registration tolerance.

## Inspect the mask, legend and stencil

`fab_margins` always writes `assembly_layers.json`. Native receive includes the same checks in `assembly-layers.json` and the repair queue. The two board faces are independent. Follow each finding to the footprint and object UUIDs at the reported coordinates. Confirm shared solder openings even when both pads use the same net. A positive overlap can run through other mask graphics or an exposed via. Point or edge contacts between separate openings are listed separately. Small gaps between pads on one component also matter.

Set `mask_web_review_mm` in the tool request or at the top of `pcb-review-profile.json`. The default 0.20 mm is a review threshold. Specify zero to omit positive web widths while retaining touching and merged openings. Compare with your supplier's registration limits and inspect the final film. The screen uses nominal native geometry, including local expansion, with a 0.00025 mm polygon chord tolerance. Plotting can merge openings or clip the legend.

Check `cross_part_paste_overlap` even with all components populated. Each row locates positive overlap on one stencil face between different footprint owners, with area, overlap bounds and source objects. Include filled footprint graphics such as `fp_rect` in the final film check. A count of D03 pad flashes alone misses drawn G36 regions. Separate windows belonging to a single package do not trigger that cross-part rule.

Check visible ink from different components for overlaps and inspect board or neighboring ink over an opening. For each native DNP footprint, inspect both owned paste apertures and external paste overlapping its lands. Excluding a part from the BOM alone does not identify a DNP site. Technical layer zones, failed geometry, excessive pair counts or unequal paste margin axes need manual film verification. The review does not choose population variants, change a footprint or certify the generated CAM files.

## Measure the copper that actually filled

Use `pour_fill_audit` after filling, not an outline screenshot or an electrical
open count. It reports unioned authored area, actual saved filled area, fill
fraction, missing area and the number, areas and bounds of disconnected filled
sections for each net and foil. Overlapping zone outlines are not counted twice.
Native holes remain voids; the observer does not repair polygons or bridge gaps
with traces, pads, vias or copper on another layer. Unfilled/stale or unreadable
geometry is unverified, never a passing contour-only result.

```sh
node scripts/cec-mcp-host.mjs board run pour_fill_audit --json '{"board":"module/board.kicad_pcb","layers":["F.Cu","B.Cu"],"profile":"module/pour-fill-profile.json"}'
```

A profile declares the connections that the pour itself must make. Use native
pad/via UUIDs for metallic terminal contact or explicit millimetre points. A
terminal on another foil is not silently projected. For example:

```json
{
  "format": "cec.pour-fill.v1",
  "connections": [
    {
      "id": "input-to-load",
      "net": "VCC",
      "layer": "F.Cu",
      "source": {"point_mm": [3, 3]},
      "sink": {"point_mm": [15, 3]},
      "path_mm": [[3, 3], [15, 3]],
      "min_fill_fraction": 0.8
    }
  ]
}
```

`{"uuid":"<native pad or via UUID>"}` replaces either point selector. UUID
contacts require positive-area overlap with that terminal's flashed metal land,
not just a centroid hit. An optional `board_sha256` pins a one-off profile;
omit it for a project profile intended to follow later revisions with stable
UUIDs. Thresholds such as the example's 0.8 fraction are project requirements,
not universal manufacturing limits.

`continuous` means that both terminals touch the **same filled component**.
Separately, the path probe reports filled sections, void spans and breaks along
an explicit polyline, or a clearly labeled straight-line probe when no path is
provided. A probe can cross a hole while the pour remains connected around it;
probe breaks are not automatically a disconnection finding. Conversely, one
connected component can still have a damaging narrow neck. Use current/loss,
minimum-width and thermal checks before treating it as a qualified power bus.

Every `bulk_receive` now emits `pour-fill.json` after the independent refill.
It automatically flags fragmented, empty or unverified fields for review and
runs a captured project-local `pour-fill-profile.json` when present. The file
is included in normal family snapshots. An explicit `pour_profile` argument
overrides it. `fab_margins` includes this audit when `pour_layers` or
`pour_profile` is supplied. This adds a review observation; incomplete private
edits remain allowed and no geometry result grants manufacturing release.

## Review fabrication and assembly evidence

| Feature | Evidence to inspect |
| --- | --- |
| Drill and annular metal | Measure finished drill-to-copper and drill-to-drill gaps, plated rings, slot widths, and vendor-specific via aspect ratio. Confirm registration, plating and coupon criteria with the quoted process. [IPC-2221 and IPC-6012 application checklist](https://www.ipc.org/sites/default/files/documents/PCBA-Checklist_0.pdf) |
| Solder pads and via protection | Confirm fitted part termination and land dimensions, stencil apertures, mask webs and which vias can wick paste. Check both KiCad drill-finish flags and the released fabrication drawing. [IPC-4761](https://www.ipc.org/TOC/IPC-4761.pdf) · [JLCPCB via covering options](https://jlcpcb.com/help/article/pcb-via-covering) |
| Impedance and matched timing | Check section widths, gaps, return foils, pad launches, via stubs and pair coupling. Sweep the stack tolerances and compare package-inclusive flight times with the source and receiver budgets. Preserve the ordered launch geometry during the clearance repair. [AMD 7 Series PCB design guide](https://docs.amd.com/v/u/en-US/ug483_7Series_PCB) |
| Power and thermal | Check complete feed and return copper, Kelvin pickoffs and local capacitor loops. Recompute static drop and spreading loss, then sweep effective capacitance, ESR, inductance, loop delay and thermal derating. Include load application and removal. [TI TPS546D24A data sheet](https://www.ti.com/lit/ds/symlink/tps546d24a.pdf) · [IPC-2152 application checklist](https://www.ipc.org/sites/default/files/documents/PCBA-Checklist_0.pdf) |
| Production | Compare part replacements with the vendor land pattern, actual package height, second-side reflow profile and available order quantity. Review edge-plating tab locations with the board house and record the impedance-coupon and inspection requirements. [IPC assembly application checklist](https://www.ipc.org/sites/default/files/documents/PCBA-Checklist_0.pdf) · [JLCPCB edge plating](https://jlcpcb.com/help/article/pcb-design-instructions-for-edge-plating) |

Keep the native DRC, process reports, electrical reruns and vendor CAM evidence with the checked board revision. Select acceptance criteria from the ordered stack and the product's documented assembly class.
