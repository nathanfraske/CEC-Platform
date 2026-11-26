# Durable whole-region PCB edits

For an arbitrary board use the [project-independent bulk workflow](pcb-agent-toolkit.md#make-a-sweeping-change-to-a-routed-board). This page describes the registered CEC product service, `cec-bulk`. Its workbench exposes `edit_begin`, `edit_apply`, `edit_inspect`, `edit_diagnose`,
`edit_sessions`, `edit_checkout` and `edit_finalize` through both its direct CLI and MCP stdio
server. The frontier agent chooses the region, topology, placement and routes.
There is no automatic optimization loop.

## Working transaction

1. Call `boards` to obtain an exact reviewed source identity.
2. Call `edit_begin` with `board`, `expected_source_sha256` and an explicit
   `intent`. This copies the immutable source family and records its semantic,
   library, environment and checkpoint bindings once.
3. Call `edit_apply` with `session`, `expected_revision` and a coordinated
   `operations` array. One batch may contain up to 256 operations and move up
   to 1024 footprints at once. A transaction may be electrically incomplete.
4. Reopen with `edit_inspect`; recover forgotten session identifiers with
   `edit_sessions`. Use `edit_diagnose` for grouped advisory moved-pad,
   track/via/pour, hole and courtyard conflicts. These findings do not block
   private editing. Call `edit_checkout` with an earlier `revision`
   to roll back, or a named `branch` to explore an alternative. Existing
   revisions remain available. No source or reviewed board is overwritten.
5. Call `edit_finalize` for an exact revision. This freezes a separate
   workbench job, compiles the generated pour subset and requires exact native
   fill stability in independently restarted workers (at most three fresh
   passes). A pending finalization resumes through `validate` or another
   identical `edit_finalize` call. Continue with `status`, `render`,
   `verdict` and `select` on that job.

Example direct invocation from the repository in WSL:

```sh
python3 scripts/cec_bulk_workbench.py --workspace /path/to/private/work \
  --call edit_apply --json-file /path/to/batch.json
```

The same JSON arguments go to the MCP `edit_apply` tool:

```json
{
  "session": "<24 hex characters>",
  "expected_revision": "<24 hex characters>",
  "operations": [
    {
      "kind": "transform",
      "uuids": ["<footprint, track, via, or copper-zone UUID>"] ,
      "origin_nm": [0, 0],
      "delta_nm": [4000000, 2000000],
      "quarter_turns": 0
    },
    {"kind": "remove_copper", "uuids": ["<explicit affected copper UUID>"]},
    {
      "kind": "route", "net": "<existing net>", "layer": "F.Cu",
      "width_nm": 250000, "points_nm": [[10000000, 10000000], [12000000, 10000000]]
    }
  ]
}
```

Other operations are `poses` (explicit absolute poses), `align` (rows/columns),
`track_path` (reconstruct a source track while retaining its anchor UUID),
`restore_copper` (restore exact removed source copper primitives), `via_move`, `via`
(clone an existing source-process template), `zone_outline`, `zone` (clone an
existing zone-process template), and `split_tracks`. Native rotation follows
KiCad's positive-angle convention in its Y-down coordinate frame. Coordinates
are integer nanometres. Route widths are explicit construction requests;
they grant no current or fabrication authority.

`board_outline` takes exact `uuids` of board-owned native Edge.Cuts lines/arcs
and an unclosed `polygon_nm` vertex list (3–1024 exact integer-nanometre
points). It replaces only those drawings with native line edges, cloning the
first selected edge's stroke/lock/process. Unselected drawings, cutouts,
footprint definitions and rules remain untouched. `edit_inspect` exposes the
board-owned Edge.Cuts UUIDs and native points. As with copper editing, private
frames may temporarily conflict or be incomplete; the operation grants no
mechanical approval. Grouped edges must have compatible single ownership.

`board_edges` takes an `edges` list (1–1024 entries), each with exact `uuid`,
`start_nm` and `end_nm`, plus `mid_nm` only for an existing native arc.
It edits those native line/arc geometries without replacing UUIDs, stroke,
lock, groups or shape class. It does not infer a nominal radius or rescale
other geometry. Explicit start/mid/end translations preserve actual curves.

Completed receiving independently requires one closed connected candidate
substrate contained in the source, with exact unchanged internal cutout rings
(including native curve identities) and conserved edge process. Polygonal
outer domains use native integer Boolean subtraction. Curved outer domains
have a bounded analytical certificate for an orthogonal four-corner boundary:
four straight sides, four native minor arcs monotone in both axes, inward-only
candidate side bounds, and each literal corner curve unchanged relative to its
corner. Native integer centers and exactly equal positive squared endpoint
radii establish the actual circles; rounded midpoints are not fitted to an
approximate nominal quarter-circle. All corner signatures, including centers,
must match exactly. This proves inward curve translations without granting
any tessellation tolerance, even when corner radii differ. Unsupported curves
and notched outer shapes fail closed. Enlargement (including 1 nm), changed
corner curves, disconnected substrate and changed holes refuse. Outline changes also
recheck all stationary and moved footprint courtyards against the candidate
edge; existing overhang credit comes only from the actual source edge.
Native full-board DRC, copper/edge clearance, connectivity, current, Kelvin,
thermal and complete stack/assembly checks remain mandatory independent gates.

## Persistence and code changes

Each session contains an immutable `baseline/`, immutable `revisions/`, named
branch pointers and an atomically replaced `HEAD.json`. Revision publication
writes and fsyncs the native frame and receipt before advancing HEAD. A failed
batch cannot publish an earlier partial mutation. Compare-and-swap revision
arguments reject stale concurrent writers.

The native frame is labelled private and unfinished. Reopening may reverse
only KiCad's known floating-item net inference, using the complete hash-bound
authorship table. Every other serialized native property must match exactly.
This is not tolerance in the final saved-board receiver.

Project settings and netclasses are restored from the bound immutable source
context. A temporarily unused source net may be omitted by KiCad's native
writer; private IR restores it only from that exact source context. A caller
cannot introduce a new net through the frame receipt.

Native groups are derived layout metadata. `group_create` takes a name and
actual member UUIDs; `group_rebind` updates an existing group name and exact
members; `group_remove` retires explicit group UUIDs without deleting material.
These operations work for CEC annotations and ordinary groups alike. Names
may be empty; new groups need at least one member. Rebinding to no members
retires the group, as does deleting its last member. Empty parent groups retire
in turn, because KiCad omits empty groups from saved boards. Source group
ownership history is not restored by `restore_copper`.

Membership must name actual native items with one group parent and no cycles.
Completed receiving checks the literal saved graph before native loading,
then requires exact saved/native metadata agreement. Group labels and member
lists grant no current, fabrication or terminal authority; independent
engineering receivers rederive those requirements from saved geometry and
source policy/manufacturer facts.

The explicit session intent deliberately authorizes changing locked layout
objects. The editor reports affected locked UUIDs and preserves native lock
bits. Fixed engineering interfaces, component definitions, ratings, rules,
Kelvin, returns, thermal and mechanical requirements remain independent gates.

Editing does not invoke source-role compilation, schematic export, placement
admission, routing admission or a physical receiver. It checks source bytes,
source companions, baseline integrity, native identity, units and bounded
serialization. Validator-code changes preserve edit history. Finalization
creates a new code-bound verification job rather than silently reusing old
candidate evidence. Source, rules, selected assembly inputs and libraries must
still match their original session bindings.

## Completed-candidate checks

The required checklist includes uncapped native source/candidate DRC and
closure, full native component and pad/net conservation, board/rule/process
conservation, independent native fill replay, completed power-conductor receiving,
all original terminal connectivity partitions, device-specific bypass
assignments, local Ground returns, native moved-footprint courtyards and board
edge containment, current debt, Kelvin replay, pair integrity,
assembly, craft and field nonregression. A native pass alone cannot select a
candidate. Each independent gate is attempted even when another gate refuses;
failed or unknown evidence remains blocking.

Source native/craft/field/current observations are cached by the complete
source family, semantic and environment inputs, native tool/library identity
and conservative observer-code closure. Pure editor/transport changes do not
invalidate them. Kelvin reuse stores only a completed, exact full-denominator
source join, with its original evidence and a separate hash-bound cache
receipt. Changed candidate evidence is always measured independently. A lost
finite validation coordinator can resume completed gate files; source/candidate
family or validator changes still refuse reuse. Native operations run in
killable sub-ten-second processes, with two workers for Kelvin constituents.

Unchanged non-Ground source pours preserve their complete literal positive
fill records. Ground and changed/new pours are explicitly compiled. This
avoids silently destroying source-owned overlapping positive fill during an
unowned whole-board refill. The independent receiver repeats the generated
fill computation. Rebuilt power pours may retire old material when actual
completed copper supplies a conservative full-current continuous path between
the same source-authoritative terminals, at the unchanged policy/current and
fabrication floors. Independent face proofs do not add parallel branch, layer
or barrel capacities. Clearance, Kelvin, current debt, return, thermal and
mechanical receiving remain mandatory. Missing/failed/unknown gates block
review selection, and review selection never grants manufacturing release.

Moved footprints need explicit native courtyard geometry; missing geometry
remains an unknown mechanical result. A move may not introduce a courtyard
conflict or new courtyard material beyond the actual substrate and its literal
existing source overhang. Declared mating and height checks remain separate.


Functional receiving observes a fixed denominator of 13 genuine native
requirements on both source and candidate, each in a separately killable
process. Exact source-family/policy/library/tool/observer bindings permit
cached source observations; candidate observations are fresh. The join checks
the complete denominator and unchanged requirements. Opaque failures require
an identical verdict and exact unchanged dependency scope to remain inherited
debt. Netclass failures have a complete native feature denominator: every
remaining candidate finding must name the same source failed UUID, full native
primitive and rule authority. New or changed failing features block; resolved
source findings may disappear. All inherited debt remains unqualified.

Thermal receiving separately reports missing physical facts: worst-case heat
coverage, component/package temperature margins and installed enclosure/air
boundary evidence. A bounded board-field screening result does not supply
these absent facts. Missing qualification evidence and failed or incomplete
thermal observations remain blocking. Functional and thermal joins are
mandatory for every completed edit. Thermal transport performs one bounded
leaf per check call, persists scalar progress, and resumes exact numerical
prefixes after client/process loss. Two independent complete screens remain
required; their shared job storage is capped at 2 GiB. See
[completed thermal leaves](completed-thermal-leaves.md).

## Why the originating chat stalled

Read-only audit of chat `019fc466-54b1-7df0-9636-a6e801d73219` found these
repeated architectural costs:

| Observed stall | Change in this workflow |
| --- | --- |
| Re-running whole source and contact compilers for each nudge; four consecutive scout calls took 44, 45, 46 and 47 seconds | Bind source once; apply explicit native batches and reopen them without role compilation |
| Each adjoining route expected its neighbour to survive at its old position | Remove/rebuild the affected set together; compare all source terminal partitions only on the completed snapshot |
| Unfinished save/reload inferred floating-via nets from stale fill | Persist explicit unfinished IR; retain strict final saved-board identity |
| Via-only clearance screening missed moved-pad/retained-copper conflicts | Inspect all moved pads and copper; final uncapped native checks remain mandatory |
| Every new special-case owner triggered another narrow integration path | One generic pose/track/via/pour editing surface with one completed-region receiving checklist |
| A first refusal hid later failures and encouraged repeated compile attempts | Complete the finite independent checklist and return grouped diagnostics |
| Broad code changes invalidated construction progress | Immutable construction revisions survive; receiving epochs remain separate and exact |
| A completed pour still had to retain its old zone UUID and location | Compare the actual native terminal partitions and rated completed copper, independent of retired pour identities |
| First fill differed across native processes | Settle the saved artifact in separately killable fresh workers before marking construction complete, then independently replay it |
| Thermal solve repeatedly exceeded a short native lease | Persist typed numerical prefixes and immutable inputs; resume bounded work without restarting completed nets |

The regression run also exposed a native mechanical preview that passed its
assertion but crashed during Python cleanup. Temporary footprints now use the
existing native deletion helper instead of transferring borrowed SWIG
ownership with `Remove()`.

The earlier compaction goal remains paused and its drafts remain unaccepted.
The new tooling exercises use private copies of reviewed source boards.
Initial evidence lives under `experiments/repack/bulk-edit-overhaul-20261106/`;
the suite portability, substantial rebuilt region and current receiving proof
live under `experiments/repack/bulk-edit-followup-20261106/`.
Unfinished frames and blocked candidates are not review-selected boards.

## Read-only native copper comparisons

`scripts/cec_native_copper_field.py PLAN.json` exposes the conformal
sheet-and-through-barrel diagnostic without invoking an editing session or
completed-candidate coordinator. It does not write CAD, admit routing, change
design rules or replace any completed-candidate check. The agent can compare
large private reconstruction alternatives before spending time on final
receiving.

The exact plan declares the source-family pin, net, native source/sink pad
identities, electrode face, current and its authority, ordered material/stack
reference, mesh size, deadline and new absolute result path. There are no
implicit operating loads, material minima or per-pin sharing assumptions.
Plans must explicitly state that the reference is not physical or numerical
qualification. A concrete schema example is
`experiments/busbars/vertical-lanes-20261106/paired-repack-v50/field-tool/current/BB3-source-plan.json`.

Use the native Python interpreter with Shapely 2.1 or later in an isolated
dependency target. Each diagnostic is bounded to at most 8.5 seconds and
belongs inside a separately killable 10-second command. Results bind the
source family, validated-plan digest, electrode face and implementation
hashes. Outputs cannot overwrite the source, its companions or the plan.
Unsupported inventory, disconnected terminals and failed conservation are
explicit declines, not successful ratings.

The model includes finite sheet resistance and angular/axial resistance of
actual through-bore polygon walls. Each electrode bank is idealized at one
potential on the selected face. Component internals, cable/contact impedance,
joint thermal behavior and factory material minima are not supplied by that
boundary condition. Pad reactions are therefore conditional model outputs,
not qualified connector currents. Mesh normalization and interpolation are
reported computational approximations, not conservative capacity bounds.

V50 exercised all nine ATX bus-bar copper legs and retained Hub/PCIe2 examples.
A trial four-layer collector reached native zero errors/opens but increased
the 3.3 V source-leg reference resistance by about 75%; it was not selected
as a replacement for the reviewed candidate. This is why visual cleanup and
zero native errors must not be substituted for an electrical comparison.

The cross-board replay also exposed a periodic wall-seam duplicate that
created a sub-resolution sliver element. Cyclic duplicate normalization now
uses the existing interface tolerance and reports its actual displacement;
four regression cases cover orientation and near-seam contacts. Real-gap
tests and the unchanged KCL/energy checks remain in the suite. These are
tool-portability results, not whole-board manufacturing or thermal signoff.

### Check individual approaches, not only the common-potential bank

A lower source-bank resistance can hide a much worse approach from one input
pad. V51 found exactly that: a broad collector improved the bank result while
the distant source pad's normalized resistance became about 10.7 times its
previous value. Two actual outer-layer collection bands fixed that weakness;
the field model includes the real pad barrels rather than assigning equal
layer currents. The final bank improved about 7.46%, three individual probes
improved, and one remained about 3.73% worse. This is explicit tradeoff data,
not a new universal requirement that every scalar must decrease.

`scripts/cec_copper_probe_plans.py BANK_PLAN.json --output-directory ABS_DIR
--normalized-current-A 1 --authority "explicit geometry probe, not a load"`
emits the individual source-pad plans. Invoke the field CLI on each plan as
a separate bounded leaf. The normalized current and diagnostic authority are
mandatory inputs. The original bank current/authority remain in the child
provenance and are not converted into per-pin load or rating requirements.
Material, electrode face, sink bank, native identities, mesh and all other
physical inputs remain unchanged. The helper does not solve, edit CAD, make
jobs, assume sharing, decide acceptance or relax any rule. It refuses existing
output directories and protected destinations; filenames are identity hashes,
not untrusted refdes/UUID path fragments.

Per-pad resistance probes expose approaches hidden by common-bank voltage
clamping; they still do not supply the physical cable/contact network or its
operating current distribution. Keep those qualification limits visible when
comparing compacted alternatives.
