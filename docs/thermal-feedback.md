# Passive contact sharing and fitted copper

Run [`board_thermal_joints`](thermal-joints.md) with the usual two hash-bound
studies and reviewed contact register. The CLI and MCP operation add
`feedback` to `thermal-joints.json`. No extra command or feature flag is
required. All results are steady DC sensitivity estimates.

## Which result answers which question?

| Field | Question | What changes |
| --- | --- | --- |
| `runs`, `coupled_checks`, `joint_checks` | What happens at the specified branch loads? | Existing whole-board grid and independent phase controls, then fixed-loss, fixed-flux hotspot windows |
| `feedback.passive_sheet` | Are those allocations plausible for passive contacts? | Solve for current sharing on the finest full sheets, retaining the mean-land thermal model |
| `feedback.levels` | Do fitted planes, finite wall spreading and individual land temperatures change the result? | Solve both whole boards with fitted copper, distributed land conductances and the passive model, first at the base resolution and then with local factors 2, 3 and 4 |
| `feedback.gap_control` | Does the in-plane dielectric grid still matter? | Keep the last metal mesh and depth sections, and reduce the target in-plane gap spacing by a factor of 1.5 on both boards |
| `feedback.depth_control` | Can heat spread sideways soon enough below a narrow trace? | Keep the last metal mesh and original in-plane spacing, and double the number of sections through every gap |

Read `feedback.complete`, `failures`, `findings`, `limit_findings`,
`worst_rise_K` and `worst_joint_C`. Completion means all seven cases ran.
A partial run retains earlier results. An out-of-limit result stays
blocking, including an exceedance unique to an added case. An incomplete
comparison with an existing exceedance preserves `limits_exceeded` and
returns `feedback_complete=false`. No comparison clears a previous hold.
The main command reports the highest joint temperature across both
families. Compare board maxima separately.

For each stage inspect `nets[net].currents_A`, `prescribed_A`, the closed
loop spread and the power balance. Each contact in `ledger.contacts`
has its own current, drop, loss, temperature and two signed heat flows.
On fitted cases the two land records also give watts entering and leaving
different parts of the land. Each board reports the peak material and
coordinates, mesh counts, loss by net, barrel UUIDs with peak axial
section currents, and both equation and energy residuals. Wall XY is
reported on the reference contour. Section current is the signed
integral through the axial cut with the largest absolute total. Local
current density at a sharp corner remains unqualified.

## Supply contact data

Keep `loads[key].current_A` equal to the compiled branch allocation on
**both** sides. These values define the prescribed controls and the total
net demand. Preserve the complete register even for an electrical open.
Optional fields in the same profile can specify an open or a resistance
table for a particular contact. This illustrative fragment assumes two
or more parallel returns and uses synthetic values.

```json
{
  "passive_open_contacts": ["return_2"],
  "passive_resistance": {
    "return_1": {
      "source": "synthetic example, replace with test ID and conditions",
      "points_C_ohm": [[20, 0.00080], [60, 0.00096], [110, 0.00122]]
    }
  }
}
```

An open carries zero current and produces zero contact loss. It retains
the specified thermal conductances. That represents an electrical defect
in an assembly that still conducts heat. Removing the blade mechanically
would need a different thermal model. An entire open bank, reversed
current, ambiguous electrode or singular response leaves the affected
calculation unassessed.

Use a measured resistance for the complete mated pair at its operating
temperature. A table replaces that pair's fixed resistance in the passive
iterations after the initial `Rhot_ohm` estimate. Its temperatures must
increase strictly and its resistances must be finite and positive.
Piecewise-linear interpolation uses the solved joint temperature.
Extrapolation is refused even during iteration. Each table needs a
nonempty source description. The profile hash binds the submitted values.
The software cannot verify a measurement, seating, aging, test current or
the correspondence between a sensor and the modeled joint. Keep the
copper, solder, cable, shunt and contact resistance budgets distinct.

## Electrical solution

On one registered net, let D inject a unit current at each mating
electrode with its native sign. Its transpose samples the corresponding
signed terminal voltage. On each board, subtract the original mating
loads from the assembled current vector to recover fixed external
injections. Only mates on the same net with opposite roles across the
interface participate. Six separately loaded supply nets remain six
separate loads even when their return blades share a common plane.

Start with a feasible split I₀ among the closed mates. Each column of C
adds one ampere to one mate and removes one ampere from the last closed
mate. Solve the grounded drilled operator A for the base and for all
zero-sum excitations Q = DC. With diagonal mating resistance R, solve

```text
Z  = Cᵀ R C + sum_boards Qᵀ A⁻¹ Q
g  = Cᵀ (R I₀ + sum_boards Dᵀ V₀)
δ  = solve(Z, −g)
I  = I₀ + Cδ
V  = V₀ + A⁻¹ Qδ
```

The inverse denotes linear solves on the free nodes. Check reciprocity,
positive differential impedance, every excitation and final KCL, total
current, terminal work and the common loop voltage. Differences remove
the independent voltage references. Include that reference offset when
checking external work against copper loss plus one I²R per mating pair.
The maximum permitted closed-loop residual spread is 10⁻⁶ mV.

A changed split invalidates an original per-circuit current allocation.
The prescribed checks still run. The additional case marks affected loop
accounting unassessed and continues to test rise, per-net copper watts,
equivalent voltage loss and terminal span. An unchanged shunt or component
load assumes the prescribed external loads still hold. Rebuild the
external circuit if the split changes a component's current.

## Thermal and geometric model

The fitted comparison uses the same saved copper and plated-hole inventory.
It matches every electrically active sheet to a drilled thermal polygon
and retains the remaining metal for heat spreading. Each fitted triangle
has separate top and bottom unknowns. Half-thickness linear triangular
stiffness on each face and area-lumped vertical columns approximate a
triangular prism. Temperature samples and Joule deposition use transposed
weights. Power contacts and component lands use physical area and linear
basis integrals. Supply and return electrodes keep the source study's
within-bank weighting.

Each plated bore has a periodic mesh in arc length, radius and depth.
Outer nodes weld to actual annulus vertices on flashed faces. A ring
can sustain an angular potential gradient. The model unwraps a uniform
wall at the nominal perimeter, including straight portions of slots.
It resolves axial, circumferential and radial current and heat. The
higher local factors use two radial intervals instead of one. Wall
cross-section is nominal perimeter times plating thickness. Ring
registration, layer depths, volume and connectivity must agree.
Unflashed layers acquire no electrode. Through drills are required.

Each dielectric gap initially has enough equal finite-volume sections
to keep the depth step at or below the finest requested board pitch.
Read `mesh.gap_sections` and `gap_depths_mm` in stack order. A single
temperature halfway through a thick slab can force all the heat from a
narrow land through a long column before it spreads laterally. Check
both dielectric controls even when the copper results agree. Drilled area and
the integrated triangular basis on every rectangular host partition
foil-to-resin exchange. Each link uses kA divided by the center distance,
including a half step to the first dielectric cell. Uncovered regions conduct through the resin occupying the
missing foil. Each gap also spreads heat laterally through supported
substrate strips. The projected cooling split applies once across the
exposed metal and remaining projected substrate, with the remaining outer
resin thickness in series with the ambient film. The model omits resin
sidewall exchange, lateral spreading within resin replacing missing foil,
bore fill, plating curvature corrections, separate mask and solder solids,
and detailed airflow. Dielectric and copper conductivities retain the
layered solver's constants.

For each contact, assign gᵢ to each physical land node in proportion to
its share of area. Solve the board heat equations with these diagonal
loads, condense the boards onto one temperature per contact, then recover
the full fields. Local flux gᵢ(Tjoint − Tᵢ) can have either sign on the
same land. The two board totals still sum to I²R. Use absolute
temperatures when board ambients differ.

Refinement targets a 3 mm half-width window at each finest prescribed
peak and adds centers for newly observed peaks more than 1.5 mm away.
The targets control planar point spacing and nearby wall steps. Inspect
actual local counts and maximum edges. They depend on native contours
and the mesher. Each stage rebuilds and solves **both full boards**.
No artificial perimeter clamps temperature, current or contact flux.
The fitted cases use the unshifted dielectric frame. The 16 original
grid-origin combinations per pitch remain separate prescribed controls.
The change from sheet to volume includes several model changes and
cannot isolate the effect of any one of them.

## Convergence, resources and verification

Within 20 iterations require field change ≤ 0.0001 K, maximum relative
loss change ≤ 10⁻⁶, current movement ≤ 10⁻⁶ A and relative table resistance
change ≤ 10⁻⁸. Recompute the electrical state at the returned temperatures
before rechecking each thermal equation and combined heat balance.
Inspect the last current and power corrections. Compare adjacent fitted
cases for movement, changes over 1 K, current, voltage and copper loss
changes over 5%, and regional redistribution. The changes are sensitivity
flags. No case supplies an error bound or hardware qualification.

Install the `thermal-mesh` extras. Run serially with one BLAS thread.
The sparse direct thermal factors can consume several GiB. Budget checks
include 1.2 million planar triangles and 1.85 million metal nodes per
board, 2.4 million total fitted thermal unknowns per pair and 64 parallel
contacts per net. Factor memory varies with fill. Keep the staged JSON
if a resource limit interrupts a run.

```sh
OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 PYTHONPATH=scripts:src \
  python -m pytest -q -rs tests/test_thermal_joint*.py \
  tests/test_thermal_passive.py tests/test_thermal_volume.py
```

The controls include an explicit interconnected nodal circuit, a separate
joint temperature with unequal ambient conditions, a heated strip at
two orientations, a three-axis linear foil field, circular and slotted
walls, and polygon intersections checked against an independent geometry
operation. For a wall of uniform section A and length L with both ends
held cold, compare R = ρL/A and the center rise I²RL/(8kA). This test
uses full end electrodes and insulated wall sides. It does not validate
the contact geometry of any real connector.

The dielectric regression drives a spatial cosine at the upper surface
of a slab with insulated sides. For spatial wavenumber s, slab thickness
d, conductivity k and bottom heat transfer coefficient H, set
β = H/(ks). The surface temperature amplitude per unit flux amplitude
is (1 + β tanh(sd)) / [ks (tanh(sd) + β)]. Compare this value as depth
spacing decreases while holding the in-plane grid fixed. This control
detects a spreading error even when the integrated heat residual is small.
