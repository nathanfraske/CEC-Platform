# Loaded DDR3 channel review

Use this experiment after the [pin and IBIS binding](ddr3-slew.md) and before changing a route to compensate for simulated skew. It adds the socket, shared module trace, one or two rank branches, DRAM pin parasitics, enable history and a write receiver screen to the existing native byte paths. It leaves the frozen ladder, board and timing gates untouched. Every case has `release_authority=false`.

## Repeat an experiment

Use the same trusted local inputs manifest and Python environment as the unloaded study. The [generator](examples/bus-physics/make_channel.py) starts with **assumed** module geometry. It labels those assumptions in the experiment. Review the layout and replace it with actual module data when available.

```sh
export PYTHONPATH="$PWD/src:$PWD/scripts"
python docs/examples/bus-physics/make_channel.py inputs.json experiment.json
python -m cec_toolkit.ddr3_review inputs.json experiment.json run-01
python -m pytest -q tests/test_ddr3_channel.py tests/test_bus_slew.py
```

The destination must be new. Read `review.json` first. It lists unsolved cases, uncovered DQ signals, questionable transitions by zero-based beat, peak rail excursions and mesh checks. A case with an available voltage history counts as modeled even if a threshold or margin is unresolved. Inspect `evidence.json` for event times, setup and hold intervals, solver residuals, loading, original ideal shots and digests. A process exit code alone says nothing about compliance. Use `--existing run-01/evidence.json` with a new output directory to recheck a **trusted** result against the same inputs and simulator code. This checks for drift. It cannot authenticate the history of a file.

The unabridged serial solver can also write an evidence stream with `python -m cec_toolkit.ddr3_channel inputs.json experiment.json`. Pin the input and code digests when sharing a result. Do not check vendor model files or customer captures into the toolkit.

## Inputs that determine the result

* For a fresh FPGA export run [cec_ddr3_capture.tcl](../scripts/cec_ddr3_capture.tcl) in a new Vivado batch session on the exact routed XC7V2000T-FLG1925 -1 checkpoint. Use `vivado -mode batch -source scripts/cec_ddr3_capture.tcl -tclargs implementation.dcp new-export`. Inspect routed-status.rpt. Retain the DCP hash, MIG XML, XDC and bitstream relationship. The script exports the pin map, delays, routed I/O and [pin-mapped IBIS](https://docs.amd.com/r/en-US/ug835-vivado-tcl-commands/write_ibis). It refuses an existing directory. Rebind the five resulting inputs. Header or byte-lane matches alone do not establish checkpoint identity.
* The optional top-level `spd` is a manifest entry with `path` and `sha256` for a raw 256-byte [DDR3 SO-DIMM SPD](https://docs.ampnuts.ru/eevblog.docs/Standards/DDR4/JEDEC_DDR3_SPD_Specification_Rev1.1_R21A.pdf). Addresses resolve from the experiment. The check covers CRC, x64 non-ECC bus with x8 4/8 Gbit devices, 1.5 V capability, address geometry, density, rank count, mirroring, tCK, tAA and selected CAS latency. It accepts the supported SPD subset only. A conflict aborts binding. Absence is a hold. The electrical substitution stays explicit even if the SPD matches. In particular, a 4 Gbit V80A model cannot qualify an 8 Gbit device.
* `layout` specifies `basis`, connector R/L/C, one `trunk`, a list of physical `ranks` and a complete `signals` map. Each line needs `ps`, `ohm`, and total `r_ohm`. Each DQ or DQS leg binds its J1 contact, DRAM signal and one signed branch adjustment in `delta_ps` per rank. Require positive resulting delays. DQS and DQS# retain polarity. Check swizzle against the actual module. One shared swizzle is supported. Micron x8 pin R/L/C values are taken from the selected component, excluding package matrices and any duplicate die capacitance. Do not include package flight inside the trace delays.
* The connector uses split shunt C and series R/L. The module uses distributed constant resistance and lossless L/C cells. Each physical rank remains attached, even when its ODT is off. DRAM package C is on the ball side of series R/L. The model sees on-die C_comp once at the terminal. The sparse trapezoidal solution includes DC IR drop and a nonlinear simultaneous solve at every driver and load. Only the original strobe banks include mutual fields. Data paths use their own native flight and design impedance. Additional simultaneously driven bits do not by themselves model crosstalk or power bounce.
* Optional `calibrations` maps a name to two digest-bound files named `source` and `offsets`. The offsets JSON must contain `source_sha256`, `board_sha256`, `profile`, `direction`, `column`, `plane`, `includes_flight` set to false, and `offsets_ps` mapping each active net to signed [rising, falling] corrections. The corrections are relative to the chosen fixture timing origin. They must exclude FPGA flight and the modeled interconnect. Apply an independently derived correction using the case's `calibration` name. Validate the physical plane and common trigger yourself. Digests cannot establish what was measured.

## Case controls

```json
{
  "direction": "write",
  "rank": 0,
  "data": {"DDR_DQ2": 1, "DDR_DQ3": -1},
  "other_odt": "off",
  "column": "typ",
  "pre_ui": 2,
  "post_ui": 1.5,
  "ramp_ps": 80,
  "vref_mv": [[0, 0], [1250, 25], [3750, -25], [6250, 0]],
  "refine": 2
}
```

* Set `direction` to write or read. Select the target with zero-based `rank`. Use `other_odt` on or off for the nonselected rank. Read requires the FPGA `dci` choice of 40 or 60 Ω. The active DRAM output uses no ODT. A write uses the configured DRAM RTT. A write's optional `odt_window_ui` gives [start, end] relative to the first nominal strobe. It gates just the non-driving submodel, leaving base clamps and C_comp in place.
* Signed data entries are first transitions. Use an empty object for the pair alone. Simulate eight alternating edges with nominal write data starting half a UI before the strobe. Read data launches concurrently and a half-UI receiver delay is hypothetical. `invert` swaps polarities. The driven preamble and postamble use linear enable weighting with `ramp_ps`. Enabling both ends from high impedance can leave no unique DC solution. The solver refuses this unless `floating_initial_v` explicitly declares a possible balanced initial voltage. Sweep it independently. Treat this as startup sensitivity. Actual tri-state buffer behavior and bidirectional turnaround remain open.
* `column` selects typ, min or max on both devices. This keeps voltage columns together, without assuming matched temperatures. `phase` defaults to reference. Writes use the FPGA die 50 Ω half-supply timing plane (`fpga_die_vtt50`). Reads solve the 25 Ω to VTT timing fixture through the selected package (`dram_ball_vtt25`). The write-only alternate uses 25 Ω at the FPGA die. Legacy repeats the earlier fixture centering. FPGA delay is applied exactly once per leg, before write launch or before read differencing. `package_indices` selects early, middle or late separately for P and N. `late_ps` adds signed launch offsets. Fixture normalization cannot predict the real driver’s relative launch phase.
* `vref_mv` is a piecewise linear list of [ps from first nominal strobe launch, mV offset]. Values hold outside the listed time range. Only DQ midpoint sensitivity follows this waveform. DQS uses P minus N. The AC/DC screen uses the fixed reference. Supply noise is outside the static I/V tables.
* Use otherwise identical cases at `refine` 1, 2 and 4. The base cell, field spacing and time step are 1.92 ps, 16 µm and 0.8 ps. The review applies the input study's numerical tolerances to crossing change, half-rail difference change, common-mode and peak rail change across adjacent meshes. Changes in threshold classification and unresolvable transitions are explicit holds. Partial case coverage cannot certify a byte.

## Read the receiver diagnostics

The write example uses the [Micron 4 Gbit DDR3 Rev N datasheet](https://www.ftcelectronics.fr/datasheets-56/MT41J256M16HA-125-E-TR.pdf#page=104), tables 24, 26–29, 46, 63, 65 and 68. DQS slew uses the differential −200 to +200 mV interval. DQ setup uses VREF to AC150 and hold uses the incoming DC100 boundary to VREF. Measure continuous time past AC and the largest contiguous over/undershoot area separately from aggregate exposure. Dwell ceilings of 105 ps for data and 175 ps for the strobe are conservative review screens. Values below a ceiling require the actual slew-dependent rule.

Only use example derating inside the supported rectangular unshaded cells, DQ 1–2 V/ns and differential DQS 2–4 V/ns. Interpolate in those cells. No extrapolation, no clipping to an edge of the table and no credit for a waveform needing a tangent correction. Evaluate only the seven bracketed sampling edges. Missing crossings, repeated crossings, out-of-window common mode and ambiguous intervals must stay visible. The read side reports hypothetical sample offsets, with no DRAM receiver derating applied to the FPGA. Real FPGA aperture, module identity, package and return paths, discontinuities, simultaneous switching, training, DM, timing uncertainty and bench validation remain separate requirements.
