# Heating at removable contacts between boards

Use `scripts/cec_thermal_joints.py` as an opt-in Python interface alongside
the [layered thermal study](thermal-mesh.md). The existing single-board
solvers continue to handle their own copper, plated walls, shunts and
other component power. The joint adds only mating loss and heat exchange.

## Run from the board toolkit

`board_thermal_joints` is a separate read-only CLI and MCP operation.
Run `board_thermal_mesh` on both boards first. Keep each native board,
its compiled design report and its mesh report with adjacent `fields-*.npz`
files. Use matching mode IDs and requested pitch sequences. Boards can
have different extents, layer counts, ambient temperatures and cooling.

Example `request.json`

```json
{
  "board": "main/pcb.kicad_pcb",
  "design_report": "main/design-intent.json",
  "mesh_report": "main/study/thermal-mesh.json",
  "mate_board": "output/pcb.kicad_pcb",
  "mate_design_report": "output/design-intent.json",
  "mate_mesh_report": "output/study/thermal-mesh.json",
  "profile": "contacts.json"
}
```

Example `contacts.json` for two mating pairs. Substitute reviewed PCB
hashes, all actual contacts, the mode ID, current allocations and
hot electrical and thermal parameters. The two sides must use matching
net names. Use a distinct key per blade even on a common return. The
command checks every branch in each selected directional bank and
requires balanced outgoing and return current on distinct nets. Opposing
roles on one net cannot satisfy that balance. The contact inventory
and its physical registration remain user-supplied evidence.

```json
{
  "format": "cec.thermal-joints.v1",
  "mode": "balanced",
  "board_sha256": {"a": "<main SHA-256>", "b": "<output SHA-256>"},
  "register": {
    "positive": {"net": "VOUT", "a": "TB1.1", "a_count": 2, "b": "J10.1"},
    "return": {"net": "COM", "a": "TB2.1", "a_count": 2, "b": "J11.1"}
  },
  "loads": {
    "positive": {"current_A": 8, "Rhot_ohm": 0.001, "ga_W_K": 0.1, "gb_W_K": 0.2},
    "return": {"current_A": 8, "Rhot_ohm": 0.001, "ga_W_K": 0.1, "gb_W_K": 0.2}
  }
}
```

```sh
OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 python scripts/cec_board.py \
  --workspace /path/to/study run board_thermal_joints --request /path/to/study/request.json
```

The same command automatically runs the [passive sharing and fitted
copper study](thermal-feedback.md) after saving the prescribed controls.
The optional `passive_open_contacts` and `passive_resistance` fields apply
only to that additional comparison. Read both sets of results.

The command checks each field against the registered PCB and mesh,
including its hash, active mask, energy and uncoupled heat equation.
The first coupled iteration uses the original board watts, including
shunts. Each later iteration rebuilds the board power vector from
fixed component heat plus a fresh temperature-dependent electrical
solve on the drilled sheets and plated walls. It keeps the supplied
contact resistance fixed. The matrix-free joint term uses the same
projection for the two-way heat transfer and land averages. Convergence
requires at most 0.001 K field change and 0.00001 maximum relative per-net
loss change within 20 iterations. The signed energy ledger is checked
separately on each board and across the complete pair.

Read `thermal-joints.json`. `sources` retains the individual grid and
limit results. `runs` records each pitch, raw board peaks, temperatures,
voltage loss per interface, signed flux, iterations and residuals.
`coupled_checks` applies the ordinary per-board limit and sensitivity
tests to the updated fields. Each board circuit drop still ends at
its terminals. Report the separate mating drops in the appropriate
external circuit. The prescribed runs retain the declared blade currents.
Read `feedback.passive_sheet`, `feedback.levels`, `feedback.gap_control`
and `feedback.depth_control`
for the separately solved currents. Check `feedback.complete`, `failures`,
`findings` and `limit_findings` even when the original runs completed.

Incomplete source studies are refused. A failure partway through the
replay retains earlier grids and identifies the failed pitch. Exceeded
limits remain blocking even if another grid improves. A successfully executed
operation can report `limits_exceeded`. Every result requires review.

## Read the numerical checks

The command runs the following prescribed checks automatically. Allow time for
**17 paired solves per pitch** including the raw run, followed by local
solves on the final pitch and seven more coupled sensitivity cases. One
pitch alone cannot establish convergence.

1. Each board uses four grid origins displaced toward decreasing X or Y by
   zero or half its actual cell spacing. All **16 combinations** use the
   original outline, drilled metal, wall thickness, component and bank
   geometry. Edge cells contain only physical material. A center exactly
   on the outside edge can conduct along an uninterrupted strip into the
   board. Internal slots and foil clearances keep their open boundaries.
2. Each combination reuses the pitch's electrical triangles. Thermal
   projections, temperatures, resistivity, electrical losses, signed
   contact flows and cooling are recomputed to convergence. Zero shift
   repeats the saved-field start and checks mask identity, full-field
   agreement within 0.05 K and absolute power redistribution at most
   10⁻⁸ W per board. Other origins start from reprojected losses.
3. `runs[].boards.a.phase_review` and the corresponding B object keep
   four matched `cases` and twelve `independent_cases`. Pair coordinates
   are always A then B. Read `pair_offsets` when matching each case to
   `runs[].joint_phases`. A failed origin leaves the other measurements
   intact and the review incomplete. Watch for movement, layer changes,
   more than 1 K variation, and limit findings on **any** origin.
   `coupled_checks` includes the usual pitch and circuit tests at each
   origin. `within_pitch_checks` also compares the raw run and every
   shifted case with one another (136 comparisons when complete). It
   records the first pair per finding. A null offset denotes the raw run.
   A change in 5 mm loss bins can reflect rebinning across a boundary.
   Inspect the physical locations. `joint_checks` reports each mate's observed range and any
   reversal of heat flow. Its 1 K spread screen is a sensitivity flag.
4. On the last raw coupled grid, each board gets a separate window around
   its own maximum, at 2×, 3× and 4× resolution with four origins per level.
   The final electrical element losses are transferred by triangle overlap.
   The local solve freezes each mate's **signed** thermal exchange and
   distributes the portion inside the window over the clipped drilled
   land. Only the artificial perimeter uses the parent temperature guard.
   The physical board edge has no added lateral cooling. An unavailable
   guard, partial wall entering the free region or failed energy check
   leaves the local result unassessed. These windows cannot test new
   electrical paths, redistribution between blades, a moved peak outside
   the window or changes in the opposite board. Read the full paired
   results alongside them. A second, centroid-based projection at the
   aligned finest window has its own peak and rise-limit finding. A
   failed control leaves all computed overlap peaks intact and marks
   the review incomplete. A single clipped triangle heating disjoint
   in-plane copper groups by over 10⁻¹² W each triggers a local review
   (tested per host). The reported watts count the affected elements
   once. This witness can miss breaks between separate elements.

Neither the shifted grids nor the finer windows replace the raw peaks.
The observed ranges describe the cases actually run. A grid convergence
index would additionally require evidence of an asymptotic regime for
the same physical quantity, as outlined in [NASA's spatial convergence
guide](https://www.grc.nasa.gov/www/wind/valid/tutorial/spatconv.html).

## Check the imposed current split

For mates on the same net, the mean terminal potentials give a necessary
test of the assumed split. Let s be +1 for current from A to B and −1
for B to A. The quantity `VA − VB − s I Rhot` in consistent voltage units
must have one common value across those contacts if each path contains
just the specified passive resistance. Taking differences removes both
arbitrary potential references. The report gives residuals relative to
the first contact and the max–min spread in mV. A single mate gives no
comparison. Check nonzero spreads against numerical uncertainty and
unmodeled series losses, then measure branch currents or solve the
interconnected electrical network. Equal residuals alone cannot verify
the split. The CLI requires positive branch allocations. The standalone
primitive also accepts a zero-current thermal bridge.

The mean-land assumption preserves the signed total. It omits direct
heat spreading between individual feet of a bank. The branch values,
hot resistances and each thermal conductance need separate evidence.

## Define the interface in Python

Compile both [intent profiles](pcb-intent.md) at the exact PCB hashes.
Specify each contact's role, selected pad UUIDs, physical face and branch
current. Use `external_source` or `external_load` only at actual off-board
boundaries. A declared external connection contributes no on-board metal.

A register maps each physical mate to two complete `ref.pad` banks.
The following Python example has one supply and one return contact.
Replace the numbers with the operating mode and measured bounds.

```python
import cec_thermal_joints as joints

register = {
    "positive": joints.Mate("VOUT", "TB1.1", "J10.1", a_count=2),
    "return": joints.Mate("COM", "TB2.1", "J11.1", a_count=2),
}
loads = {
    key: dict(current_A=8.0, Rhot_ohm=0.001, ga_W_K=0.1, gb_W_K=0.2)
    for key in register
}

def bind(side, path, expected_sha, model, H, scenario):
    return joints.bind_side(path, expected_sha, model, H, register, side,
                            component_power=scenario.get("component_power", {}),
                            scenario=scenario)

a = bind("a", path_a, sha_a, model_a, H_a, mode_a["scenario"])
b = bind("b", path_b, sha_b, model_b, H_b, mode_b["scenario"])
qa, qb, report = joints.evaluate(a, b, loads, Ta_C, Tb_C)
```

Run from the repository root with `scripts` and `src` on `PYTHONPATH`.
Use the matching `cec_thermal_planes.extract` model and
`cec_thermal_layered.assemble` result H for each board and each pitch.
The default terminal face is F.Cu. Specify `a_layer` and `b_layer`
individually for backside landings. Repeated pads require the exact
`a_count` and `b_count`. Different contacts may share a net. They may
not reuse any pad. Each bank must lie on connected, drilled metal
with the opposite electrical role to its mate.

For CSV registers with `Main,Output,Net` headings, use
`read_register(path, expected_sha256=..., nets={"VOUT", "COM"}, expected_count=2, a_count=2, b_count=1)`.
Bare references mean pad 1. This importer keys the loads by the Main
column and selects all rows on the specified nets. Pin the reviewed
file and count independently. The physical correspondence of two
same-net connectors, mating alignment and fit require separate verification.
Supply all positive and return contacts. A missing load, repeated terminal,
wrong net, incomplete bank or reversed role raises an error.

The scenario binds each current magnitude to the compiled electrode
ledger on that board. Omitting a scenario permits prescribed-current
experiments and sets `branch_currents_verified=false`. The standalone
`evaluate` function uses supplied currents. Use nonnegative DC current magnitudes
in amperes, hot resistance in ohms per **complete mating pair**, and
strictly positive thermal conductances in W/K from the joint to each
land. A milliohm is 0.001 Ω. Keep contact resistance separate from solder,
copper, shunt and harness terms. Positive component loss at a modeled
connector is refused. The caller must also avoid duplicating any of
these losses under other aliases.

## Couple the two fields

For each bank the weights are the area fractions of the union of all
selected lands intersecting the drilled active sheet and the retained
thermal cells. The same fractions average the land temperature and
distribute its signed flux. Use full-grid vectors of absolute temperatures
in °C. When a solver reports rise, add that board's ambient first.

```text
P = I² Rhot
Tjoint = (ga Ta + gb Tb + P) / (ga + gb)
qa = ga (Tjoint - Ta)
qb = gb (Tjoint - Tb)
qa + qb = P
```

Positive watts enter the board. A hot board can export heat through a
contact even at zero current. Clamping a negative flux destroys this
balance. The joint has no separate heat sink or thermal mass.

The mean-land approximation distributes the same flux sign across a
bank even when its feet have very different temperatures. Check
`land_review` for the largest span and fraction of land area receiving
heat opposite the local joint-to-cell gradient. `mean_flux_conflicts`
lists affected mates across all grids and origins. The diagnostic ignores
bank flows up to 10⁻¹² W and temperature differences up to 10⁻⁸ K.
An affected mate warrants a model with individual foot conductances or
measured heat paths. The check does not alter energy or apply a rating.

For steady linear board operators the exact elimination of each joint
gives conductance `g = ga gb / (ga + gb)` between the means. Row k of
B contains the weights of bank A and the negated weights of bank B.
The combined index order is all cells of A followed by all cells of B.

```python
import numpy as np
from scipy import sparse

B, g, q0 = joints.linear_terms(a, b, loads)
mask = np.r_[H_a["mask"], H_b["mask"]]
U = B[:, mask]
# A0 is the block diagonal of both cooling operators on retained cells.
# p0 contains only the two independent board ledgers in the same order.
A = A0 + U.T @ sparse.diags(g) @ U
rhs = p0 + q0[mask]  # common ambient and rise unknowns
```

For distinct ambient temperatures subtract
`U.T @ (g * (U @ ambient_vector))` from the rise RHS.
For large contacts apply the low-rank correction as a matrix-vector
product to avoid dense fill. Update temperature-dependent copper losses
to convergence. Use either this operator or the incremental fields
from `evaluate` in a converged iteration. Adding both counts the pair twice.

Re-evaluate the final absolute fields to check signed fluxes and the
ledger. Verify both board equation residuals separately and require
combined heat rejection equal to board copper, components and all mating
losses counted once. Retain every failed grid, raw maximum, contact hot
spot, convergence decision and release hold. The primitive checks its
own energy balance only. It cannot establish board convergence, contact
rating, seating, thermal calibration, degradation or safety.

## Replay

```sh
PYTHONPATH=scripts:src python -m pytest -q -rs tests/test_thermal_joint*.py \
    tests/test_thermal_passive.py tests/test_thermal_volume.py
```

The tests compare an independent explicit joint node with the eliminated
operator and exercise unequal cooling, drilled land areas, reverse flux,
zero current, source declarations, invalid inputs and energy accounting.
