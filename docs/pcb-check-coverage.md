# Finding checks that a profile missed

A complete run against an incomplete profile can miss the important failure. Use the native terminal inventory as an independent starting point. Read the results with the schematic, fitted variant, manufacturing artwork and system boundary.

## What now runs automatically

`board_intent` writes `coverage_survey` in `design-intent.json` even when no constraints have been supplied. The same data follows a captured intent through receiving. Open the report and inspect these groups.

| Output | Review question |
| --- | --- |
| `physical_scope.connector_candidates` | Which contacts on apparent external connectors have no path binding, including return and shield contacts? |
| `physical_scope.signal_bindings_without_loop` | Which signal, clock and differential connections lack an explicit closed-loop study? Inspect the actual loop status separately. |
| `physical_scope.rail_candidates` | Which apparent rails have many terminals, sparse declared roles or a long straight-line distance from a pin to its nearest apparent grounded capacitor? Inspect both cap pads, loading and mounting. |
| `findings` | Are pair loads asymmetric, strobe families omitted, clocks or switch nodes unbound, or sense, reference and shield paths exposed to shared current? |
| [Byte study](bus-physics.md) | Do all nine data and mask paths have a strobe, return, package, rated module mapping and exercised switching cases? Are nearby unnamed-by-profile differential pairs closing up? |

These candidates depend on names and terminal counts. Nonstandard names, connector conventions, package-internal returns and intentional multi-drop nets require manual mapping. A capacitor candidate can be DNP. The nearest one can have the worst routing. An apparent strobe without a study prompts a model review. Other inferred groups stay advisory. Pin names and proximity confer no electrical credit.

## Where to spend the next review hour

Rank the work by consequence, exposure and whether evidence already bounds the effect. The following priorities assume a fast, dense mixed-signal board with switched supplies. Reorder for the actual product. Each last column describes a repeatable way to challenge a clean result.

| Priority and question | Evidence needed beyond today's screen | Regression to keep |
| --- | --- | --- |
| 1. Does each physical receiver see a legal clock and threshold? | Fitted rank and device map, fly-by segment and connector delays, actual controller bin, calibrated driver and ODT states, receiver waveform mask and training across PVT | Swap a rank clock, add a load, omit a mask and vary reference noise independently. Check both directions and both data edges. |
| 1. Can the reference return through a real transfer? | Actual signal and return pads, padstacks, antipads, island boundaries, power-to-ground decoupling, connector and package return, measured or extracted mounted impedance | Cut a reference, unflash a via, move a slot and sever a stitch. Require a complete alternative path or an explicit hold. |
| 1. Does load current move a shared reference? | Regulator, VTT, VREF, shunt and connector drops at the receiver, simultaneous switching spectra, PDN impedance and effective capacitance under bias | Exercise both load polarities, remove a populated capacitor and drive opposite bit patterns. Compare local VREF to local ground at the sample time. |
| 1. Does the energy model match a physical operating mode? | Endpoint currents and alternate sources, converter and contact losses, power balance, convection and mounting paths, transient duty, component case and junction models | Disconnect a source pour, change a neck or contact, reverse a current and run a grid and boundary sweep. A thermally warm island can carry zero current. |
| 1. Will fabricated copper preserve isolation and timing? | Positive and negative film, plated bore and registration tolerances, real mask expansion, solder and etch capabilities, via fill, copper profile and stack coupons | Expand same-foil edges together, move only one reference foil, displace a drill separately, then compare native and plotted voids and overlaps. |
| 2. Which nearby signals were omitted? | Curved, broadside and co-planar coupled intervals, simultaneous aggressors, termination states, roughness, glass and dielectric dispersion, via and connector discontinuities | Drive adjacent lines quiet, aligned, inverted and skewed. Change slew and material independently. Check every bank against its native stations and omitted lengths. |
| 2. What crosses the board boundary? | Actual cable and mating variant, exposed ports, ESD current path and chassis bond, off-state backfeed, inrush, sequence and unpowered pins | Disconnect each supply and cable independently. Compare bare shield tabs with assembled shell continuity and verify return to enclosure. |
| 2. Can this board be assembled and measured? | Populated variant and polarity, paste transfer, reflow shadowing, hidden joints, mechanical keepouts under deflection, access with fixtures and cables fitted | Overlay stencil, BOM, placement and CAD. Probe the far load on each rail. Confirm alternate footprints and test pads do not create unintended stubs. |
| 3. Which assumptions fail in service? | Temperature and humidity range, contamination, vibration, shock, strain around large packages and nearby fasteners, aging and component derating | Compare cold and hot start and sustained operation. Repeat worst cases on tolerance-corner assemblies and inspect stressed connections. |

## Prevent false closure

1. Freeze board and profile digests, fitted population, layer order and operating states. Keep alternate material or board revisions in distinct reports.
2. Compare the *independent* terminal inventory against declared paths, driver and load coverage, field scope and available bench locations. Separate an omitted check from an observed defect.
3. Pick one credible failure in each critical row. Inject it in a private coupon or modified copy. Check that the resulting finding identifies the right net, location, revision and reason. Preserve the valid control.
4. Compare raw units, energy or charge balance, independent limits and a second spatial or time resolution. Unstable topology, incomplete coverage and nonconvergence stay visible. Never select the most favorable run.
5. Re-run [receiving](pcb-review.md) on the edited revision and inspect any new or displaced findings. Compare extracted results with coupons and first-article data before upgrading confidence.

The [thermal checks and Elmer coupon](pcb-review.md#thermal-validation) have different domains and boundary assumptions. A successful local coupon validates only its declared case. The [closed return estimator](pcb-return-loops.md) measures a selected loop. A single leg against ground does not establish mixed-mode impedance. The [byte model](bus-physics.md) reports conditional sensitivities. None of these establishes assembled-system compliance.
