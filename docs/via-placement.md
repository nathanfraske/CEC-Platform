# Placing vias in loaded copper

Use this when a via might relieve a loaded return corridor, steal copper from
a neighboring rail, or require moving a signal escape. The planner proposes
individual edits on a saved, filled native board. It does not edit a board,
infer loads, certify a barrel, or select a board for production.

## From a board to a proposed edit

1. Pin the exact board, project/rules and baseline solve. For **each electrical
   load case** specify the current, net, individual source/sink pad UUIDs and
   injection faces, native stack, dielectric thicknesses, assumed via plating,
   resistivity and mesh. Use a separate process per graph:

   ```sh
   export PYTHONPATH=src:scripts OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
   timeout 10s /usr/bin/python3 -m cec_pipeline.via_graph BOARD.kicad_pcb CASE.json NEW_DIR --budget-s 8
   ```

   This produces a paired `graph.npz` and `receipt.json` or fails. A
   normalized 1 A source-to-sink probe is useful for resistance; it is not an
   operating-load specification. The solver currently supports up to six
   copper layers. Do not substitute a coarser net/contact graph on failure.
   The [graph regression fixtures](../tests/test_via_graph.py) exercise actual
   source and sink binding and native copper-layer mapping.

2. Bind a real baseline thermal field independently. Supply `x`, `y` in mm
   and `board_C[z,y,x]` in °C from the same native board and coordinate system.
   The signed-off source for the modeling assumptions is the underlying solve,
   **not** the planner. Its JSON receipt identifies the board SHA, field SHA,
   thermal case ID and the exact copper-slice map. Do not assume that thermal
   slice numbers equal KiCad layer IDs: intervening FR-4 slices matter. Label
   the thermal reference explicitly if it is reused to rank multiple DC cases;
   it is not a thermal solve for each of those cases.

3. Assemble a request as in the [portable planner fixtures](../tests/test_via_planner.py).
   Each input file is `{"path":"relative/to/manifest","sha256":"…"}`. The
   manifest identifies the via template by UUID, native layer display names,
   `field_net`, baseline cases by ID, thermal reference, `sites_nm`, ring
   radii in mm, general clearance and any `net_clearance_mm` overrides. Set
   `allow_local_windows` only for nets where a local **via** opening is
   permitted. It is not an exemption for a route, drill collision or changed
   fill elsewhere. Protect sense and force copper explicitly where needed.
   Give realistic grid pitches and choose unique sites. Set `native_screen_limit`
   to the number of sites to evaluate and `limit` to the number to return. Results
   report positive, actually screened and eligible counts separately.

4. Run the planner from the local repository with KiCad's Python bindings:

   ```sh
   timeout 10s /usr/bin/python3 -m cec_pipeline.via_planner REQUEST.json --output NEW_PLAN.json
   ```

   The generic MCP operation is `cec-board.via_plan` with a `manifest` path.
   The registered CEC `cec-bulk.via_plan` also takes `expected_sha256`.
   The latter resolves manifest paths under its private campaign workspace;
   escaping references and stale pins are refused. Installed CLI aliases include `cec-via-graph`,
   `cec-via-plan` and `cec-via-fill-guard`.

## Reading the ranking

| Mode | Electrical evidence | Thermal evidence | Route and geometric constraints |
|---|---|---|---|
| Add a same-net through-via | Voltage spread (mV) across physically contacted, modeled layers; a useful place to share current | Temperature spread (K) across those layers | Copy a real through-via template; reject collisions, rule areas and unauthorized foreign fill |
| Move a foreign-net via out of a return | Old minus new mean sheet loss density in a ring around the via (mW/mm²); barrel heating is not part of this specific score | Old minus new local reference peak (K) | Retarget incident endpoints on their original net, width and layer with axis/45° paths. Refuse ambiguous interior connections, pad anchors and locked/grouped geometry |

The electrical proxy must be positive in every requested DC case. The ranking
keeps nondominated alternatives by worst-case electrical proxy, thermal
proxy, signed additional route length and layers needing antipads. These are
not predicted milliwatts saved or degrees cooled. A gate can overturn the
top suggestion. If no credible site exists, keeping the parent is a result.
Removing a redundant via/stub is a separate direct edit with its **own**
source-net check, not an inferred planner instruction.

## Receiving an edit

Apply **one** returned `operations` array to a private, pinned native edit
transaction. Do not concatenate alternatives or replay operations after a
placement change. Refill/save and verify stable fill; rerun native DRC/opens
and compare violation identities, not just counts. Compare
authored geometry, footprints, stack, protected nets and mating constraints.

```sh
timeout 10s /usr/bin/python3 -m cec_pipeline.via_fill_guard BEFORE.kicad_pcb AFTER.kicad_pcb WINDOWS.json --output NEW_DELTA.json
timeout 10s /usr/bin/python3 scripts/cec_via_trial_gate.py --before-board BEFORE.kicad_pcb --after-board AFTER.kicad_pcb --before BEFORE_EVIDENCE.json --after AFTER_EVIDENCE.json --policy REQUIREMENTS.json --output NEW_VERDICT.json
```

The fill policy schema is `cec.via_fill_policy.v1` with `before_sha256`,
`after_sha256` and `windows` (empty is valid). Each window has a net,
layer names, integer `at_nm` and `radius_mm`. The fill guard compares the
*union* of actual saved copper per net/layer. Any gained or lost area
outside the declared local windows fails. Review unusually large windows;
never permit a whole rail just to make a candidate pass.

Rerun current/loss on the edited net, pierced nets and return for all load
splits. Compare the width **and current** at the throat, integrated watts
over fixed physical windows (also search for a shifted worst window), and
source-to-load resistance. Check barrel current against an actual process
requirement. Rerun the changed-board thermal operator with the same physical
sources and boundary conditions. A fresh temperature field at the actual
peak, not the local ranking or a DRC pass, decides the temperature result.
The trial evidence receiver checks matching cases, units, metrics, board
bytes and evidence digests. Missing manufacturing/current evidence is not
a pass; neither a successful receiver nor a private edit grants release.

The [trial receiver tests](../tests/test_via_trial_gate.py) exercise case identity,
source hashes, electrical and thermal metrics, and manufacturing evidence.
