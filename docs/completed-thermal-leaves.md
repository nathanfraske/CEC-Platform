# Completed-board functional and thermal leaves

The completed workflow receives saved candidate geometry independently. Valid
changed Kelvin contours and contact positions can pass fresh native clipped
isolation, connectivity and inner-departure checks. Source contour equality is
not a qualification requirement. Contact identities, typed electrical lineage,
actual conductor separation, native clearance, fabrication, current, return,
pair and assembly requirements remain independently mandatory.

## Functional observation contract

`cec_pipeline.completed_requirements.CHECKER_IDS` is the exact finite denominator
of 13 genuine native functional checkers. It includes Kelvin locality/layers,
inner departure and connector-tap discipline; actual fabrication stackups and
through vias; assigned netclass dimensions; via/pad legality; IC supplies and
grounds; buck-cell placement; device-specific bypasses; and hot/sensitive
separation. Native DRC, fill, rated copper, returns, pairs and assembly are
separate required receivers. Nominal synthesized pour boxes are not substituted
for actual copper clearance.

Run `observe(path, checker_id, board_hint=..., timeout_s=8.0)` once per checker
and board in its own externally bounded process. Observation completion does
not mean the measured checker passed. The source observation may be reused only
under the exact saved family, board identity, filtered observer closure and
environment contract. Candidate observations are fresh.

`receive(source, candidate, before_list, after_list, board_hint=...)` requires
the exact full denominator with no duplicates. A positive native result may
qualify changed input geometry. An inherited source failure requires both the
entire verdict/detail/payload and the complete native dependency scope to be
exactly unchanged. Netclass findings instead enumerate every actual failed
native primitive: each remaining candidate failure must be the identical
source failed primitive and rule authority. This permits unrelated repairs
without a category/count waiver. It remains explicit unqualified debt. Missing metadata,
unknown route geometry, errors and timeouts block. Only literal genuine
device-absence results are accepted as not applicable.

## Thermal work-unit API

The API lives in `src/cec_pipeline/completed_requirements.py`:

1. `thermal_inputs(path, board_hint=...)` identifies the actual source heat
   contract, uncovered devices, unverified loss assumptions, missing package
   temperature margins and installed enclosure evidence. The legacy hardcoded
   `component_temperature_qualified=False` flag is not used as the reason for
   those findings.
2. `thermal_topology(path, board_hint=..., timeout_s=8.0)` verifies source-only
   copper and emits a scalar `mesh_receipt`. Generic lower-bound native
   polygon/drill connectivity can justify refining any real contact topology.
   Final raster parity is mandatory for every declared physical terminal.
   Existing cell, memory, contact, attempt and inherited time limits stay fixed.
3. `thermal_solve(path, topology_observation, board_hint=..., timeout_s=8.0,
   continuation_dir=...)` advances a dedicated numerical scenario. A fresh
   scenario first checkpoints its actual native/scalar preparation, then its
   immutable typed numerical input pack. Later
   leaves reuse that exact source/code/parameter-bound pack, retaining all actual
   masks, width fractions, pad cells, barrel links and lateral conductivity.
   They do not transfer native handles or create electrical graph shortcuts.
4. A pending result has `pending=True`, `complete=False`, `ok=False`, and a
   `continuation_progress` receipt. Strictly increasing revisions prove progress;
   revisions can jump when several actual nonlinear Picard iterations fit in
   one leaf. Pending results omit the repeated full heat inventory. They are
   never temperature qualifications.
5. Continue only while the exact epoch remains valid, revisions increase and
   the reported finite work-unit cap is respected. The cap is
   `outer_iterations * (3 * configured_nets + 60) + 3`, with at most five original
   rho(T) outer iterations, the original 60 nonlinear inner iterations and
   unchanged tolerances. Large electrical graphs checkpoint their assembled
   sparse system, then their completed voltage solution before reducing physical
   Joule heat and spatial current. `next_electrical_phase` identifies
   `graph_and_voltage`, `voltage` or `physical_field_reduction`; the complete-net prefix advances only after the
   unchanged Kirchhoff and terminal-work/Joule checks pass. The additional
   pack contains typed node identities, physical resistor endpoints/resistances
   and solved voltages, with the same source/code/current/temperature epoch.
   Vector reductions retain endpoint heat addition order, sheet/barrel
   separation, max-density fields and the exact stable global top-512 rank.
   The preparation phase is `source_declared_native_and_heat_prepared`.
   Its revision is one; subsequent received revision is the sum of the explicit
   `preparation_revision` and `numerical_revision`. Each points to a committed
   owned pack. Numerical receipts also retain their original finite numerical
   limit. The combined Hub limit is 483, with no repeated identical leaf.
   Temperature iterations may batch only when measured iteration and checkpoint
   costs leave a conservative reserve inside the same inherited deadline.
6. Two independent scenario directories must each produce a completed solve.
   `thermal_join(path, [first_final, second_final], board_hint=...)` requires
   complete electrical injection and operations, identical geometry/currents/
   boundaries, nonzero finite rise, the original confirmation agreement, and
   unchanged 30 C rise / 105 C temperature limits. A completed design screen is
   reported separately from production temperature qualification. Missing
   physical facts remain named and unqualified.

Every native/numerical leaf needs an external process deadline no longer than
9.7 seconds, with a kill grace no longer than 0.2 seconds. A controller advances
one leaf per invocation; it need not remain alive between leaves. A timeout,
unchanged state or unsupported numerical phase is not permission for identical
cold retries, longer native leases, reduced currents, linear thermal physics,
disabled rho(T), ideal barrels or relaxed limits.

## Durable state and bounds

`scripts/cec_thermal_continuation.py` owns the dedicated continuation directory.
Its owner marker prevents cleanup in an unrelated nonempty directory.
`latest.json` points to one committed numeric NPZ. Atomic replacement retains
the old committed pack until the new manifest is durable, then removes older
revisions. A separate immutable input pack is retained under `numeric-inputs/`.
A `preparation/` child pack retains the actual source-only filled native file
bytes and scalar heat/configuration/provenance. Every resume binds the resolved
semantic authority closure (including non-stem schematic/BOM/library data),
stable physical environment settings, native artifacts and referenced library
identity. It avoids refilling every zone and exporting the same schematic for
every electrical prefix. Native handles never cross process boundaries.
Retire both owned child packs before the root after committing the final receipt.
The owned `preparation/` store binds the verified source-only geometry and
scalar heat/current/boundary facts to their complete source, policy,
manufacturer, library, environment and tool closure. Resuming numerical work
checks those identities without refilling and re-exporting unchanged inputs.

NPZ loading always uses `allow_pickle=False`. ZIP lengths and NPY header shapes
are checked before allocation. Every array has a numeric dtype, exact shape,
size and SHA-256 descriptor; nonfinite data, unknown native objects and altered
source/code/current/heat/stack/boundary parameters refuse reuse. Tuple-keyed
dielectric maps and cell-pair ordering are encoded losslessly.

Each pack has a 512 MiB uncompressed numeric-array limit and bounded metadata.
The continuation directory has a recursive 2 GiB physical-storage cap. The
enclosing job controller applies a shared 2 GiB cap across both independent
scenarios and indexed receipts, with conservative space for atomic replacement.
After a complete scenario receipt is committed, its explicitly owned
preparation, immutable inputs and latest numerical cache can retire; the
independent result remains. It never deletes unrelated files. Keep only the
latest numerical state and immutable inputs, without per-iteration array archives.
Retirement preflights the complete owned tree before deleting any file and
refuses directory aliases. Owner markers retire last; exact empty directories
left by an interrupted cleanup can be removed when the controller resumes.

## Observed scope

On the Hub proof, meshes at 0.4 and 0.2 mm missed real contacts; a 0.15 mm mesh
passed every declared terminal within the unchanged resource limits. Final
canonical job `4bf03a84bbdc8d85643f4ef3` completed topology in 6.56 s,
source/heat preparation in 3.82 s and immutable numerical inputs in 3.74 s.
An ordinary post-cache leaf took approximately 1.5–2.8 s, versus 6.67 s with
repeated preparation. Focused large Ground graph/voltage/physical-field leaves
took 4.57 / 3.94 / 1.99 s.

The final canonical receiver completed both independent nonlinear screens
through 114 bounded observations (one topology, 56 first-scenario leaves and
57 confirmation leaves), with a largest recorded leaf of 7.25 s. Both screens
completed three coupled iterations and agreed to approximately 1.7e-11 C:
136.733918 C at the declared 50 C ambient. The 86.733918 C rise exceeds the
unchanged 30 C / 105 C limits. Missing package/heat/enclosure facts also remain
blocking. Of 21 completed gates, thermal alone failed. Its owned preparation,
input and numerical caches retired after the final receipts.

These are measured software/model observations, not universal runtime promises
or physical board/package/enclosure temperature qualification. The [native continuation tests](../tests/test_bulk_thermal_transport.py) exercise the retained thermal evidence.

The regression fixture runs the actual native nonlinear/rho(T) solver both
normally and through durable continuation. Temperature grids, Joule loss and
the complete retained bottleneck records match. Actual gaps, foreign bridges,
drills, false raster component merges, stale receipts and malformed numerical
archives remain blocking.
