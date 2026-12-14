# Slew sensitivity from effective IBIS exports

Use this local companion to [bus physics](bus-physics.md) when comparing an ideal-edge sweep with a particular I/O configuration. The study keeps the existing passive ladder and replaces its ideal boundary conditions. It has no release authority. It does not alter a board, profile, signoff limit or acceptance gate.

The core accepts two resistive fixtures per transition and tabulated IBIS I/V data. The supplied binding is intentionally narrow. It covers the XC7V2000T-FLG1925 commercial -1, 1.5 V HP byte lanes, FAST SSTL15 and differential SSTL15 with split DCI, 1600 or 1066 MT/s MIG configurations and the V80A alternate 4 Gbit DRAM family. A different module, speed bin, FPGA or buffer selector needs an independently verified binding. No vendor tables ship in the repository.

For socket loading, branched ranks, DRAM ball timing, optional SPD checks and receiver waveform checks, continue with the [loaded channel review](ddr3-channel.md). It reuses this manifest and includes a runnable experiment generator.

## Run

Use the same Python, NumPy, SciPy, native dependencies and script search path as the original byte study. This command reads trusted local files only. Keep the manifest outside remote requests and the model files outside version control. Capture stdout in a new file.

```sh
export PYTHONPATH="$PWD/src:$PWD/scripts"
python -m cec_toolkit.ddr3_slew inputs.json cases.json > slew-result.json
python -m pytest -q tests/test_bus_slew.py tests/test_bus_physics.py
```

Use this shape for the input manifest. Include every file in the table below. Paths resolve from the manifest's directory. Pin the hashes after verifying provenance. Computing a digest over an unknown source only identifies the bytes.

```json
{
  "profile": "4g1600",
  "lane": 0,
  "files": {
    "board": {"path": "review.kicad_pcb", "sha256": "<64 hex digits>"}
  }
}
```

| File key | Required input |
| --- | --- |
| board | Unaltered saved KiCad board |
| stations | Ordered native stations JSON with `board_sha256` and `stations` keyed by net |
| geometry | Matching byte profile with native `lanes`, `legs`, `transients` and `board_sha256` |
| package | Grade report with `board`, `part`, `grade`, and `mig_sha256` keyed by profile |
| pins | CSV columns `net,ball,contact,mig,bank,minimum_fs,maximum_fs` plus the profile name as a column of assigned balls |
| mig | MIG project XML for that exact configuration |
| routed_io | Vivado routed `report_io` text including device, speed, use, slew, I/O standard and termination |
| environment | Capture metadata, including a line ending in `part xc7v2000tflg1925-1` |
| ports | Capture TSV with `port, direction, package_pin, io_standard, diff_partner_pin, bank, min_package_delay_fs, max_package_delay_fs` |
| capture | Effective pin-mapped FPGA export from the implemented design |
| reference | Installed Vivado virtex7.ibs from the capture toolchain |
| dram | Manufacturer-authored V80A 1.5 V file containing MT41J512M8RH |
| read, write, write_fast | Pair-only reference shots for read, write and write-fast. Each contains `board`, `analysis`, `profile`, `result` and a job list such as `["calculator-1118",0,"write-fast","pair",1,"none",1,1]` |
| solver, frozen | Current and archived bus_transient.py files. The loaded ladder must match both byte for byte |

Archive the exact routed checkpoint hash, FPGA part and temperature grade, MIG project and generated settings, tools, constraints, module part, ranks and SPD. In the same Vivado session open the approved routed checkpoint and export `report_io`, the port and package properties, and [write_ibis](https://docs.amd.com/r/en-US/ug835-vivado-tcl-commands/write_ibis) with pin mapping. Compare all rank controls, clocks and addresses. Matching byte curves alone cannot prove the design identity. Treat the report's off-chip setting separately from the receiver DCI selector. Use the bank circuit and [AMD's DDR3 termination guidance](https://docs.amd.com/r/en-US/ug586_7Series_MIS/Termination?contentId=Iyt4xbETbV6YAptNwNM~jQ) to establish the latter.

Example cases use both directions and give the read DCI hypothesis explicitly.

```json
{
  "write-coarse": {"direction":"write","refine":2,"match_time_step":true},
  "write-fine": {"direction":"write","refine":4,"match_time_step":true},
  "read": {"direction":"read","dci":40},
  "read-alternate": {"direction":"read","dci":60},
  "slow-source": {"direction":"write","driver_column":"min","load_column":"min"},
  "phase": {"direction":"write","alignment":"mean_midpoint"},
  "fit": {"direction":"write","fit":"unit_box"},
  "late-n": {"direction":"write","late_ps":[0,4]},
  "data": {"direction":"read","dci":40,"net":"DDR_DQ3","pattern":"11010011"}
}
```

* `refine` is 1, 2 or 4. Divide 1.92 ps cells, 0.016 mm field spacing and 0.8 ps steps by this factor. With `match_time_step` the base step is 0.4 ps. At factors 2 and 4 this reproduces the reference study's two meshes. Compare adjacent scales with identical remaining arguments in `mesh_comparisons`. Inspect the maximum changes and all holds. A successful process exit can include unresolved cases.
* `driver_column` and `load_column` select typ, min or max independently. Each uses the voltage, temperature, C_comp, tables and fixtures from that column. An independent combination can mix supplies. A matching column name can mix temperatures. Neither establishes a simultaneous board corner.
* `beats` is 8 by default or 1 for isolation. Each 1 in the binary data pattern toggles the driven level. A 0 holds it. The first bit must toggle. DQS alternates every UI, starting with P rising and N falling unless `invert` is true. Source phase sensitivity `late_ps` is ordered P, N. `package` selects per-leg early, middle or late with indices 0, 1 or 2. The data mode uses the first entry.
* Data runs are isolated on their own ordered route. Where the profile only specifies one DQ impedance, other data bits inherit it. There is no DQ-to-DQS phase, mask, eye or simultaneous switching qualification in this mode. DM is write-only. A clamp table that omits the driven voltage range stops that case.
* The established workflow keeps its 0–1 V Gaussian reference waves. Its slopes are normalized per ns. The new per-leg and differential slopes describe modeled volts per ns. Inspect receiver swing and crossing level before comparing. A normalized slope cannot be interpreted as the loaded physical slew.

## Electrical method and limits

The narrow reader follows the [IBIS tabular conventions](https://ibis.org/ver7.2/ver7_2.pdf). For each two-load sample, solve for pull-up and pull-down factors with positive current into the device. Use the supply-relative voltage for high-side tables and preserve the signed current. With pF and ps the capacitive term is in A.

```text
k_up I_up(VDD - v) + k_dn I_dn(v) =
    (V_fixture - v) / R_fixture - C_comp dv/dt - I_clamps(v)
```

Use a shape-preserving cubic interpolant for the fixture voltage and derivative. Fit on the common time interval. Replay both resistive loads through a separate forward integration and report errors at the original knots. This is a consistency test using the same fixtures. Large excursions of the raw factors can indicate severe sensitivity even with tiny replay error. The optional unit-box least-squares comparison considers the four boundaries and feasible interior. It changes the fit. Neither approach establishes a calibrated absolute delay.

The reader refuses unsupported selected sections, parasitic fixtures, singular fits, unknown values and out-of-range evaluations. A missing interior I/V point bracketed by two exact zeros is treated as zero. Dynamic clamp ODT is included only for a declared non-driving submodel. Do not put a second linear termination across it. The write driver is the FPGA output, the receiver is the DRAM ODT model. The read driver is the non-ODT DRAM model, the receiver is the FPGA input curve. Receiver C_comp and driver C_comp appear once each. Retain the board vias, explicit launch elements and selected coupled sections. A sparse trapezoidal solve reduces the nonlinear system to the terminal voltages at each step. Piecewise-linear currents supply the Jacobian.

The fixture time origin is removed. The default write phase is half supply on the VTT-loaded fixture. The default read phase is the mean of two fixture swing midpoints. The alternative write phase tests this convention. Splice consecutive transitions halfway between launch centers. Inspect `tail_delta` for discarded drive-state history. The first and last levels are driven. This omits enable, bias, Hi-Z, training, actual preamble and postamble timing, bus turnaround and other ranks. The 0.05 tail and coefficient flags and 1 mV replay flag are numerical review markers only.

Apply FPGA flight as a pure delay once per leg, before write launch or separately at read reception before differencing. Omit package RLC. If replacing it with a package network, remove the scalar flight and reconcile reference planes first. Avoid double counting on-die capacitance and measured package or I/O delays.

The strobe decision uses P minus N. Half-rail P minus N timing is a diagnostic. DQ uses receiver half-supply plus static ±25 mV sensitivity. For available model thresholds report incoming DC-to-zero and outgoing zero-to-AC chord slopes, common mode and recrossings. Rail excursion includes duration and volt-time beyond each supply. No tangent correction, overshoot allowance, setup, hold or derating credit is inferred. A [Micron 4 Gbit DDR3 example](https://www.ftcelectronics.fr/datasheets-56/MT41J256M16HA-125-E-TR.pdf#page=104) illustrates why the correct device, speed-bin tables and waveform rule matter. Use the actual DRAM receiver limits for writes and FPGA limits for reads.

Before timing closure, add the measured or validated package, connector, module routing and rank networks, broadband loss and return paths, real ODT sequencing, reference and rail noise, byte coupling and calibrated launch and receiver behavior. Validate against independent fixture and hardware captures. Until then every result has `release_authority=false`.
