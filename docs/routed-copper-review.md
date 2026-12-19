# Routed copper review, 18 December 2026

**All five revisions are diagnostic.** The [review receipt](../checkpoints/review-20261218-copper-repairs/receipt.json)
links the November parents, the exact saved boards and the separate refills
checked by the native receiver. The automatic trials rejected promotion.
The manual changes include locked routes outside the automatic edit scope.
The aggregate routing, thermal and release gates remain in force.

## Findings before and after

| Routed reference | Netclass findings | Planned corridor tracks / vias | Saved zone pads / tracks / vias | Unqualified via / pad overlaps |
| --- | ---: | --- | --- | ---: |
| ATX 24-pin | 48 → 0 | N/A | 0 / 0 / 0 | 7 → 0 |
| EPS 8-pin | 23 → 0 | 56 / 21 → 41 / 18 | 6 / 16 / 10 → 6 / 1 / 4 | 0 |
| PCIe three-port | 24 → 0 | 0 / 7 → 0 / 0 | 0 / 0 / 8 → 0 / 0 / 0 | 2 → 0 |
| Hub | 38 → 0 | N/A | 1 / 0 / 0 | 0 |
| 12VHPWR | 127 → 100 | N/A | 0 / 0 / 0 | 0 |

One via can have both a diameter and a drill violation. The planned
corridor counts unique route objects intersecting the derived cable
reservations. Saved zone counts include each contact with a reserved
outline on each layer, even when KiCad has cleared a hole around it.
This explains the seven PCIe vias and eight contacts. The shared buses
have no per-cable planning rectangles. Both checks remain available.

### Physical changes

* **ATX.** Eleven locked ground stitches now use 0.60 mm lands and 0.30 mm
  drills and connect GND to GND2. Each retains its UUID. The twelfth
  (`37c7b200`) now lands wholly inside C21.2 at (27.31, 52.41) mm with
  explicit fill and cap. Its 0.35 mm land has about 0.040 mm to the pad
  boundary. The tests still reject all twelve original drills. Other work
  includes the C25 and C27 supply land escapes.
* **EPS.** Moving the clock trunk to the back and terminating it with a
  centered, filled and capped via in U1.25 cleared the clock incursions.
  The existing local-via rule applies to that 0.35 / 0.25 mm transition.
  CI rechecks physical containment. The controller ground, strap, threshold,
  data and 3.3 V paths changed. Ten dangling tracks and one dangling via
  disappeared. The outstanding F.Cu intrusions are 3.3 V track `9b6db20c`
  and vias `6379a5d2`, `9c249bc7`, `f701e231`. On B.Cu, U4_PR1 via
  `10c25fb3` and six TB13/TB14 ground pads intersect the C1 collector.
  Address the connector bank and force collector together. Clearance
  cutouts alone give no evidence of a usable sheet cross-section.
* **PCIe.** The three-port revision relocates the obstructing transitions
  and repairs the R2/R13 supply escapes. The two centered CAN vias at U2
  require terminal launch evidence. The unchanged profile still flags
  them. A supplemental return-path run with a 0.75 mm terminal search
  and a 0.10 mm² minimum found about 0.124 mm² of projected GND per pad.
  Six reference mapping holds remain even in that run. The two-port
  reference is unchanged.
* **Hub.** A 1.003 mm wide section of the KVM rail outline moved 0.639 mm
  with its route. Four additional stitches keep both CAN legs within the
  declared local return search on the updated pitch. The two existing
  BLACKOUT_SENSE return gaps and the J_USB.S1 contact with the back-side
  PSU_5V_KVM outline remain open.
* **12VHPWR.** The source and reference match. Eighty width findings remain
  on combined force and sense nets. Nine ground vias and one FAN_TACH via
  each fail two minima. Widening the sensing branches indiscriminately
  would violate other clearances. Trace the force paths through the shunts
  and resistors, size their copper separately, then prove Kelvin isolation
  at the actual pads. The current checks grant no new blanket exemption.

The records retain the remaining craft and design findings, including
increases such as 822 → 826 queue rows on PCIe. A smaller netclass count
alone does not establish a better signal path. Component placement, pad
nets, the rule files, the product profiles and all surviving lock states
were preserved. Each board directory in the new checkpoint has a
`route-changes.csv` keyed by native UUID. A missing before or after row
indicates addition or removal. Layer IDs are native KiCad integers. Explicit
via finish flags are separate from board defaults.

## Balanced-load diagnostic

Temperature rise in K from the unchanged intent profiles, in order of
0.80, 0.40 and 0.20 mm grid pitch. Each figure is the raw maximum.

| Board | Previous | Revised | Revised peak location at 0.20 mm, in mm |
| --- | --- | --- | --- |
| EPS, 14.6 A per cable | 51.22 / 41.76 / 40.05 | 37.55 / 33.68 / 32.43 | 58.65, 22.65 |
| PCIe, 12.5 A per cable | 30.74 / 29.99 / 29.54 | 30.80 / 30.02 / 29.58 | 49.65, 26.85 |
| 12VHPWR, 50 A total | 201.43 / 168.65 / 160.72 | 201.43 / 168.66 / 160.73 | 17.25, 68.85 |

All three screens **fail** and report mesh sensitivity. The EPS C2 low-side
terminal span changed from 33.05 / 22.99 / 22.40 to 12.25 / 10.27 / 9.95 mV.
PCIe's fine result cannot override the other grids. 12VHPWR also exceeds
multiple drop limits. Its shared return spans 82.57 mV on the finest grid
and accounts for 3.88 W of the modeled 9.79 W copper loss. The peak is
near J4.5. Review the return bank and the shunt-to-connector sections
before another full-load evaluation.
These are steady copper transport screens with assumed current sharing and
cooling. They do not predict assembled temperatures or certify ampacity.
The automatic trials provided no thermal assessment for ATX or Hub.

## Replay

Use the repository's board-tools environment with KiCad 10.0.9. The first
command returns nonzero while any scoped screen is blocked. The full JSON
includes the offending IDs, layers and nets. The tests independently reload
the PCB files, check source connectivity, run native refill with schematic
parity, and preserve the historic negative cases.

```sh
python3 scripts/cec_copper_review.py --json > copper-review.json
python3 -m pytest -q tests/test_native_design_sweep.py tests/test_laid_pour_incursion.py \
  tests/test_published_route_craft_refresh.py tests/test_pour_clearance_repair.py
node scripts/cec-mcp-host.mjs board run board_review --json "$(cat docs/examples/pcb-intent/cec-boards.json)"
```

Use each project's `receive.json` and `thermal-modes.json` for the
profile-driven engineering checks. The copper command alone does not run
a thermal solve. A badge for the native checks supplies no release approval.

Both `cec_fr.refill_zones` and its isolated worker now inspect the original
fill before clearing it, settle the zones and verify all board properties
on a temporary native save before replacing the destination. The previous
project-synchronizing save dropped the board-only fabrication, stack and
via protection settings on an ATX and EPS replay with KiCad 10.0.9.
