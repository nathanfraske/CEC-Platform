# Native design sweep

The failing run at `8febf77f` reported 29 **sheets** in the static generator
audit and 31 **layouts** in KiCad DRC. A sheet can contain multiple findings.
The native gate still requires zero errors and zero opens. It does not confer
routing, thermal, assembly or fabrication approval.

## Schematics

The audit now reads the placed unit and common graphics from the sheet's own
qualified symbol definitions. The old short-name lookup missed nine local
definitions and could borrow another library's pins. The audit handles
multiline records, repeated pin numbers, exact mid-wire labels and explicitly
junctioned tees. A nearby label or an isolated junction still fails.

Twenty of the original sheets needed drawing changes. The other nine passed
with the corrected parser alone. The generators and their affected leaves now
route clear of connector bodies, resistors and transceivers. The common
power, bypass and button placements are shared with the KVM carrier.
The updated parser also exposed two loose wire ends in each of the earlier
ATX sheets. Removing those stubs preserved both 72-net exports.

KiCad XML netlist comparison preserved all Hub Enterprise and common-block
pin memberships. On the KVM carrier, moving the TVS separated the fused
input from ground. Only F1.2, D6.1, C30.1 and U7.9 through U7.13 moved,
all to `/08-compute-power/MAIN5V_F`. Native ERC errors on those three
unfinished projects were respectively 71, 6 and 11 before repair and
71, 6 and 10 afterward. The existing DRAFT rules still apply. Unfinished
pin and driver decisions remain open.

The six registered Standard projects now run native ERC even when the
parent contains only sheet references or the staging directory carries
a DRAFT marker. All 47 sheets across these six hierarchies passed the
project's error-only native check. Without the project settings, KiCad
reported 50 disconnected labels on four roots. The regression repeats
this stricter check and verifies each reported label by UUID, exact wire
endpoints, matching sheet pin name and at least two distinct pins on the
exported net. An unverified label or another error fails the regression.

## Layouts

The six August diagnostic boards and the 12VHPWR source were superseded by
the corresponding routed designs in the [November review](../checkpoints/review-20261105-outline-compaction/receipt.json).
All seven files remain subject to DRC. The following counts are from the
original error-only sweep. Each replacement had zero errors and zero opens
both saved and after a private refill with all track errors and schematic
parity enabled.

| Original input | Errors | Opens | Main problems |
| --- | ---: | ---: | --- |
| 12VHPWR source | 74 | 15 | Narrow tracks, hole clearance, obsolete power path |
| 12VHPWR candidate | 19 | 102 | Clearance, incomplete routing |
| 24-pin ATX candidate | 22 | 97 | Edge and hole clearance, retired terminals |
| EPS candidate | 4 | 27 | Hole clearance, old load connectors |
| Hub candidate | 30 | 13 | Short, mask bridge, via dimensions, missing C36 and C37 |
| Two-port PCIe candidate | 12 | 199 | Clearances, incomplete routing |
| Three-port PCIe candidate | 5 | 223 | Courtyard overlap, hole clearance, stale C8 nets |

Each replacement uses its existing review PCB and matching custom rules.
Copying only the PCB loses group-specific plated-over via and local escape
rules. The project-wide design minima and severities are unchanged, and no
DRC exclusions were added. The Hub and two-port PCIe projects now include
the review's explicit netclass assignments. The EPS schematic now specifies
the Bourns footprint already used for the selected CSS2H-2512R-L500F parts.
All six routed candidates passed component, footprint, pad-net, jumper and
assembly-state comparison. The EPS intent keeps both return blades per cable
and checks 88 poured paths. The 12VHPWR source keeps its stricter 40 mm,
two-via, outer-layer route budgets.

The [archive inventory](../old-revisions/layouts.sha256) identifies the
other 24 records in place. Eleven snapshots each contain the same unfinished
Hub and ATX routing inputs. Rewriting or moving them would break receipt
replay. The pre-rev3 EPS and fabricated Hub alpha are historical records.
The alpha's four 0.2005 mm USB pad-to-hole clearances still violate its
0.25 mm requirement. The archive preserves that evidence.
Only these exact paths and SHA-256 digests leave the active DRC set.
Missing or changed records fail verification. A skeleton also requires its
populated routed sibling to stay in the sweep. To check any historical
layout directly, run `scripts/drc.sh path/to/board.kicad_pcb`.

## Engineering holds at the November checkpoint

The [follow-up copper review](routed-copper-review.md) supersedes the counts
below for the five revised references. The November boards remain unchanged
for independent replay of the failures.

The separate netclass check reported under-minimum features on
12VHPWR, ATX, EPS, Hub and three-port PCIe. Passing KiCad's native rules
does not resolve those findings. CI verifies each candidate PCB
and rule file against its own review receipt. Swapping only the board
into the older projects would have left 441 features across seven files
outside the old rules. Of these, 429 were independently verified as bounded
escapes or local vias. Twelve locked ATX ground vias were blocked by the
geometry check. Eleven stitch the two ground planes without a bounded
surface-pad connection. The twelfth, `37c7b200` at (27.217006, 52.022984) mm,
partially overlaps C21.2. Simply increasing drill and annulus sizes creates
clearance violations. A regression requires the independent geometry gate
to report the twelve undersized drills on the frozen ATX input.

The high-current corridor check
rejected 56 tracks and 21 vias on EPS and seven vias on three-port PCIe.
EPS also had ten dangling-track warnings and one dangling-via warning
in the candidate score.

The Hub and ATX assembly policies previously paired each routed board with
the other board's September placement seed. Both now resolve the same two
hash-pinned routed candidates in `beta/assembly/hub-atx-routed-pair.json`.
They passed 382 assembly checks under the existing contract, including
contacts, hardware and vent reservations. Physical mating still needs
verification. No candidate has passed the aggregate route gate.
The saved scores and intent results are diagnostic. No thermal claim is made.

## Replay

Use the repository's KiCad 10 and board-tools environment from the root.
The December replay used KiCad 10.0.9. Reports from the ordinary sweep are
under `build/check-all/<relative-project>/<stem>/`.

```sh
scripts/check-all.sh
python3 scripts/cec_layout_archive.py .
python3 -m pytest -q tests/test_native_design_sweep.py tests/test_pcb_review_examples.py \
  tests/test_cl25_checks.py tests/test_hub_in2_pours.py tests/test_pcb_intent.py \
  tests/test_thermal_geometry_parity.py tests/test_mezzanine_contract.py
```
