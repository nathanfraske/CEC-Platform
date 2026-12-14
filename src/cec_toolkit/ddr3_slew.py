"""Local, hash-locked Virtex-7 HP / DDR3 byte slew experiment. Never a release gate."""

import csv
import json
import re
import sys
from hashlib import sha256
from pathlib import Path
from xml.etree import ElementTree

import numpy as np

from .bus_slew import characterize, trace, measure, mesh_difference
from .ibis_source import Library

OUTPUT = "SSTL15_DCI_F_AUX20_HP_O"
INPUT = "SSTL15_DCI_AUX20_HP_IN{}_I"
SELECTOR = "SSTL15_DCI_F_AUX20_HP_MS"
DM = "SSTL15_F_HP"


def unique(rows, key):
    result = {}
    for row in rows:
        name = row[key]
        if name in result:
            raise ValueError("duplicate_binding:" + name)
        result[name] = row
    return result


def checked(entry, base):
    path = base / entry["path"]
    data = path.read_bytes()
    if sha256(data).hexdigest() != entry["sha256"]:
        raise ValueError("hash_mismatch:" + path.name)
    return data


def bind(files, digests, profile, lane):
    """Cross-check the routed report, MIG, escape pin inventory and effective buffer export."""
    if type(lane) is not int or not 0 <= lane < 8:
        raise ValueError("invalid_ddr3_lane")
    package = json.loads(files["package"])
    if (
        package["board"] != digests["board"]
        or package["mig_sha256"][profile] != digests["mig"]
        or package["grade"] != "commercial"
        or package["part"] != "xc7v2000tflg1925-1"
    ):
        raise ValueError("package_or_mig_binding")
    mig = ElementTree.fromstring(files["mig"])

    def xml(tag):
        values = mig.findall(".//" + tag)
        if len(values) != 1:
            raise ValueError("ambiguous_mig_value:" + tag)
        return values[0].text

    for key, value in {
        "TargetFPGA": "xc7v2000t-flg1925/-1",
        "DataWidth": "64",
        "MemoryVoltage": "1.5V",
        "InternalVref": "0",
        "emrOutputDriveStrength": "RZQ/7",
        "mr2RTTWR": "Dynamic ODT off",
    }.items():
        if xml(key) != value:
            raise ValueError("unsupported_mig:" + key)
    period = int(xml("TimePeriod"))
    rate = {1250: 1600, 1875: 1066}.get(period)
    odt = {"RZQ/4": 60, "RZQ/6": 40}.get(xml("emrRTT"))
    if not rate or not odt:
        raise ValueError("unsupported_rate_or_termination")
    part = "xc7v2000tflg1925-1"
    if not re.search(
        r"\bpart\s+" + re.escape(part) + r"\s*$", files["environment"].decode(), re.MULTILINE
    ):
        raise ValueError("capture_part_mismatch")
    libs = {k: Library(files[k], digests[k]) for k in ("capture", "reference", "dram")}
    fpga, reference, memory = libs.values()
    exported = unique((r.split() for r in fpga.single("pin")[1]), 0)
    choices = fpga.selector(SELECTOR)
    selected = [OUTPUT, INPUT.format(40), INPUT.format(60)]
    if ("component", "MT41J512M8RH") not in memory.index:
        raise ValueError("unexpected_dram_family")
    if sorted(choices) != sorted(selected):
        raise ValueError("unexpected_dci_selector")
    for name in selected + [DM]:
        if fpga._block(name) != reference._block(name):
            raise ValueError("installed_curve_mismatch:" + name)
    report = files["routed_io"].decode()
    if not re.search(r"\bDevice\s*:\s*xc7v2000t\b", report) or not re.search(
        r"Speed File\s*:\s*-1\b", report
    ):
        raise ValueError("wrong_routed_device")
    io = unique(
        (
            [v.strip() for v in row.split("|")]
            for row in report.splitlines()
            if row.startswith("|") and "| ddr3_" in row
        ),
        2,
    )
    project = unique(
        (p.attrib for p in mig.findall(".//Pin") if p.get("name", "").startswith("ddr3_")), "name"
    )
    actual = unique(csv.DictReader(files["ports"].decode().splitlines(), delimiter="\t"), "port")
    pinmap = unique(csv.DictReader(files["pins"].decode().splitlines()), "net")
    holds = [
        "capture_checkpoint_identity_unproved",
        "preliminary_fpga_models",
        "module_die_package_and_socket_unverified",
        "v80a_4gbit_substitute",
        "dci_impedance_unconfirmed",
        "rank_and_odt_state_unverified",
        "no_io_timing_or_derating_credit",
    ]
    controls = {}
    for role in ("cs_n", "odt", "ck_p", "ck_n", "addr"):

        def group(rows):
            return sorted(n for n in rows if n.startswith("ddr3_" + role + "["))

        required = group(project)
        if (
            not required
            or required != group(io)
            or any(project[n]["PADName"] != io[n][1] for n in required)
        ):
            raise ValueError("routed_control_mismatch:" + role)
        mismatch = [
            n
            for n in required
            if n not in actual or actual[n]["package_pin"] != project[n]["PADName"]
        ]
        controls[role] = dict(mig=len(required), capture=len(group(actual)), mismatch=mismatch)
        if mismatch or group(actual) != required:
            holds.append("capture_control_mismatch:" + role)
    strobe = [f"DDR_DQS{lane}_{s}" for s in "PN"]
    names = {n: f"ddr3_dqs_{s}[{lane}]" for n, s in zip(strobe, "pn")}
    names.update({f"DDR_DQ{i}": f"ddr3_dq[{i}]" for i in range(8 * lane, 8 * lane + 8)})
    names[f"DDR_DM{lane}"] = f"ddr3_dm[{lane}]"
    bound = {}
    for net, port in names.items():
        pin = pinmap[net]
        ball = pin["ball"]
        config, row, capture = project[port], io[port], actual[port]
        role = "DQS" if net in strobe else "DM" if net == f"DDR_DM{lane}" else "DQ"
        standard = {"DQS": "DIFF_SSTL15_T_DCI", "DM": "SSTL15", "DQ": "SSTL15_T_DCI"}[role]
        lo, hi = int(pin["minimum_fs"]), int(pin["maximum_fs"])
        if (
            not 0 < lo <= hi
            or (lo, hi)
            != (int(capture["min_package_delay_fs"]), int(capture["max_package_delay_fs"]))
            or pin["mig"] != port
            or {ball, row[1], pin[profile], config["PADName"], capture["package_pin"]} != {ball}
            or {pin["bank"], row[8], capture["bank"]} != {pin["bank"]}
            or {config["IOSTANDARD"], row[7], standard, capture["io_standard"]} != {standard}
            or capture["direction"] != ("OUT" if role == "DM" else "INOUT")
            or row[3] != "High Performance"
            or row[10] != "FAST"
            or config["SLEW"] not in ("", "FAST")
            or config["VCCAUX_IO"] != "HIGH"
            or row[6] != ("TRISTATE" if role == "DM" else "BIDIR")
            or (role == "DQ" and (row[11] != "DCI SPLIT" or row[17] != "External"))
            or exported[ball][1:3] != [port, DM if role == "DM" else SELECTOR]
        ):
            raise ValueError("byte_pin_or_setting_mismatch:" + net)
        bound[net] = dict(
            port=port,
            ball=ball,
            contact=pin["contact"],
            role=role,
            bank=pin["bank"],
            standard=standard,
            slew=row[10],
            on_chip=row[11],
            off_chip=row[12],
            selector=exported[ball][2],
            package_ps=[lo / 1000, (lo + hi) / 2000, hi / 1000],
        )
    pair = [bound[k]["ball"] for k in strobe]
    if (
        len({v["bank"] for v in bound.values()}) != 1
        or len({v["ball"] for v in bound.values()}) != 11
        or any(actual[names[n]]["diff_partner_pin"] != p for n, p in zip(strobe, reversed(pair)))
        or pair not in [line.split()[:2] for line in fpga.single("diff_pin")[1]]
    ):
        raise ValueError("strobe_pair_or_bank_mismatch")
    if xml("CustomPart") == "TRUE":
        holds.append("custom_module_template")
    if int(xml("C0_MEM_SIZE")) > controls["cs_n"]["mig"] * 4 * 2**30:
        holds.append("x8_4gbit_density_incompatible")
    info = dict(
        profile=profile,
        ui_ps=period / 2,
        rate=rate,
        odt_ohm=odt,
        device=xml("MemoryDevice"),
        capacity_bytes=int(xml("C0_MEM_SIZE")),
        pins=bound,
        controls=controls,
        holds=holds,
        fpga_models_checked=selected + [DM],
        release_authority=False,
        sources={
            k: dict(revision=v.single("file_rev")[0], date=v.single("date")[0])
            for k, v in libs.items()
        },
    )
    return info, fpga, memory


class Study:
    """Small serial studies. The manifest is local trusted input, never accepted over MCP."""

    def __init__(self, path):
        manifest = json.loads(path.read_bytes())
        self.digests = {k: v["sha256"] for k, v in manifest["files"].items()}
        files = {k: checked(v, path.parent) for k, v in manifest["files"].items()}
        self.lane = manifest["lane"]
        self.info, self.fpga, self.memory = bind(
            files, self.digests, manifest["profile"], self.lane
        )
        stations = json.loads(files["stations"])
        self.geometry = json.loads(files["geometry"])
        self.cases = {k: json.loads(files[k]) for k in ("read", "write", "write_fast")}
        if {w["board"] for w in self.cases.values()} | {
            w["analysis"] for w in self.cases.values()
        } | {self.geometry["board_sha256"], stations["board_sha256"]} != {self.digests["board"]}:
            raise ValueError("stale_native_geometry")
        if (
            files["frozen"] != files["solver"]
            or files["solver"] != Path(__file__).with_name("bus_transient.py").read_bytes()
        ):
            raise ValueError("passive_ladder_version_mismatch")
        self.routes = stations["stations"]
        self.pair = [n for n, v in self.info["pins"].items() if v["role"] == "DQS"]
        if self.geometry["lanes"][self.lane]["dqs"] != self.pair or any(
            not np.allclose(
                pin["package_ps"], self.geometry["legs"][net]["package_ps"], atol=1e-6, rtol=0
            )
            for net, pin in self.info["pins"].items()
        ):
            raise ValueError("native_package_delay_mismatch")
        self.references = {}
        for key, w in self.cases.items():
            q = w["profile"]
            direction = key.split("_")[0]
            expected = self.geometry["transients"][f"{self.lane}-" + key.replace("_", "-")]
            if (
                q["banks"] != expected["banks"]
                or q["launch"] != expected["launch"]
                or any(
                    q["ports"][net]["z_ohm"] != expected["ports"][net]["z_ohm"] for net in self.pair
                )
                or q["direction"] != direction
                or list(q["ports"]) != self.pair
                or q["pairs"] != [self.pair]
                or w["job"][1:] != [self.lane, key.replace("_", "-"), "pair", 1, "none", 1, 1]
                or w["result"]["status"] != "sensitivity"
            ):
                raise ValueError("invalid_linear_reference:" + key)
            self.references[key] = dict(
                source_10_90_ps=q["ports"][self.pair[0]]["rise_ps"],
                normalized_edges=w["result"]["fine"]["edges"],
            )
        self.cache = {}
        self.fits = {}

    def _models(self, role, direction, driver_column, load_column, dci, fit, alignment):
        rate, odt = self.info["rate"], self.info["odt_ohm"]
        if direction == "read":
            if role == "DM" or dci not in (40, 60):
                raise ValueError("invalid_read_termination_or_mask")
            tx, rx = self.memory, self.fpga
            driver = f"{role}_34_{rate}"
            load = INPUT.format(dci)
            memory_model = driver
        elif direction == "write" and dci is None:
            tx, rx = self.fpga, self.memory
            driver = DM if role == "DM" else OUTPUT
            prefix = "DM" if role == "DM" else role + "_34"
            memory_model = load = f"{prefix}_ODT{odt}_{rate}"
        else:
            raise ValueError("invalid_direction_or_dci")
        if memory_model not in self.memory.selector(role):
            raise ValueError("dram_selector_mismatch")
        sink = rx.terminal(load, load_column, driving=False)
        if direction == "write" and sink.submodel != f"{odt}ohm_ODT_{rate}":
            raise ValueError("missing_non_driving_odt")
        if fit not in ("raw", "unit_box"):
            raise ValueError("unknown_fit")
        key = "/".join((driver, driver_column, fit, alignment))
        if key not in self.cache:
            source = tx.terminal(driver, driver_column, driving=True)
            edges, report = characterize(source, unit_box=fit == "unit_box", alignment=alignment)
            self.cache[key] = (source, edges)
            self.fits[key] = report
        source, edges = self.cache[key]
        return (source, sink, edges), key

    def run(
        self,
        *,
        direction,
        driver_column="typ",
        load_column="typ",
        dci=None,
        fit="raw",
        alignment=None,
        net=None,
        refine=1,
        beats=8,
        package=(1, 1),
        late_ps=(0.0, 0.0),
        invert=False,
        pattern=None,
        match_time_step=False,
    ):
        """Alternating driven BL8 by default. No Hi-Z, rank switch or reciprocal package network."""
        pins = self.info["pins"]
        role = "DQS" if net is None else pins[net]["role"]
        if (
            (net is not None and role == "DQS")
            or beats not in (1, 8)
            or (pattern is not None and role == "DQS")
        ):
            raise ValueError("use_whole_dqs_pair_or_one_data_bit")
        if (
            len(package) != 2
            or any(i not in (0, 1, 2) for i in package)
            or len(late_ps) != 2
            or any(not np.isfinite(v) or abs(v) > 50 for v in late_ps)
        ):
            raise ValueError("invalid_package_or_phase")
        alignment = alignment or ("vtt_half_rail" if direction == "write" else "mean_midpoint")
        model, key = self._models(role, direction, driver_column, load_column, dci, fit, alignment)
        ui = self.info["ui_ps"]
        q = self.cases[direction]["profile"].copy()
        names = self.pair if not net else [net]
        if net:
            template = self.geometry["transients"][f"{self.lane}-{direction}"]["ports"]
            default = next(n for n in template if pins[n]["role"] == "DQ")
            q.update(banks=[], pairs=[], ports={net: template.get(net, template[default])})
        # The Z, extracted banks and launch assumptions are inherited. Deliberately
        # discard the ideal edge, normalized receiver, old resistor and old delay.
        start = 2 * ui
        q.update(
            dt_ps=0.4 if match_time_step else 0.8,
            cell_ps=1.92,
            field_step_mm=0.016,
            duration_ps=start + (beats - 1) * ui + 2000,
        )
        events = {}
        delays = {}
        for j, n in enumerate(names):
            actions = pattern if pattern is not None else "1" * beats
            if len(actions) != beats or set(actions) - {"0", "1"} or actions[0] != "1":
                raise ValueError("invalid_transition_mask")
            sign = (-1) ** (j + int(invert))
            events[n] = []
            for idx, change in enumerate(actions):
                if change == "1":
                    events[n].append((start + idx * ui + late_ps[j], sign))
                    sign *= -1
            delays[n] = pins[n]["package_ps"][package[j]]
        result, t, rx = trace(
            self.routes, q, dict.fromkeys(names, model), events, delays, ui, refine=refine
        )
        result.update(
            fit_key=key,
            events={name: [list(e) for e in ev] for name, ev in events.items()},
            ui_ps=ui,
            package_indices=list(package),
            dci_ohm=dci,
            holds=result["holds"] + self.info["holds"],
        )
        if net:
            centers = [(v["expected_ps"], v["sign"]) for v in result["ports"][net]["edges"]]
            result["vref_sensitivity"] = {
                str(offset): measure(
                    t, rx[net] - (model[1].vdd / 2 + offset), centers, ui, model[1].thresholds
                )
                for offset in (-0.025, 0.025)
            }
            result["holds"].append("isolated_data_line_no_coupling")
        fit_data = self.fits[key]
        if any(
            f["coefficient_min"] < -0.05 or f["coefficient_max"] > 1.05 for f in fit_data.values()
        ):
            result["holds"].append("nonunit_drive_coefficients")
        if any(a["peak_error_mv"] > 1 for f in fit_data.values() for a in f["fixtures"]):
            result["holds"].append("fixture_replay_over_1mv")
        if any(
            v.get("hold") or v.get("ac_hold") or v.get("dc_hold")
            for rows in result.get("vref_sensitivity", {}).values()
            for v in rows
        ):
            result["holds"].append("vref_sensitivity_crossing_unverified")
        if driver_column != load_column:
            result["holds"].append("independent_device_columns_check_supply_consistency")
        return result

    def report(self):
        return dict(
            release_authority=False,
            binding=self.info,
            sha256=self.digests,
            code_sha256={
                name: sha256(Path(__file__).with_name(name + ".py").read_bytes()).hexdigest()
                for name in ("ddr3_slew", "bus_slew", "ibis_source", "bus_transient")
            },
            linear_reference=self.references,
            driver_fits=self.fits,
        )


def batch_report(study, cases):
    groups = {}
    for key, record in cases.items():
        config = record["config"].copy()
        scale = config.pop("refine", 1)
        group = groups.setdefault(json.dumps(config, sort_keys=True), {})
        if scale in group:
            raise ValueError("duplicate_case_and_mesh")
        group[scale] = key
    comparisons = []
    for group in groups.values():
        for m in (1, 2):
            if m in group and m * 2 in group:
                a, b = group[m], group[m * 2]
                row = dict(coarse=a, fine=b)
                try:
                    row["max_absolute_change"] = mesh_difference(
                        cases[a]["result"], cases[b]["result"]
                    )
                except (KeyError, ValueError) as exc:
                    row["hold"] = "unresolved_mesh:" + str(exc)
                comparisons.append(row)
    return dict(study.report(), cases=cases, mesh_comparisons=comparisons)


def main():
    study = Study(Path(sys.argv[1]))
    cases = json.loads(Path(sys.argv[2]).read_bytes())
    if not isinstance(cases, dict) or not 1 <= len(cases) <= 256:
        raise ValueError("invalid_batch")
    results = {}
    for key, config in cases.items():
        try:
            result = study.run(**config)
        except (ValueError, np.linalg.LinAlgError) as error:
            result = dict(holds=[str(error)], release_authority=False)
        results[key] = dict(config=config, result=result)
    print(json.dumps(batch_report(study, results), allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
