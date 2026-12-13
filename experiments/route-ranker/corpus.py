"""Generate a family-split PCB routing corpus from an attributed native-board catalog."""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
from time import perf_counter

import numpy as np

from receipts import digest, read, write


def seed_for(key):
    return int.from_bytes(sha256(key.encode()).digest()[:8], "big")


def catalog(path):
    """Adapter for pcb-corpus. Preserve original source and license receipts."""
    boards = []
    for row in sorted(read(path / "manifest.json"), key=lambda r: r["id"]):
        folder = path / "boards" / row["id"]
        src = read(folder / "SOURCE.json")
        license_file = folder / src["licence_file"]
        if not license_file.is_file() or src["repo"].casefold() != row["repo"].casefold():
            raise ValueError(f"Unbound source or license for {row['id']}")
        boards.append(dict(id=row["id"], family=src["repo"].casefold(), board=str(folder / "board.kicad_pcb"),
                           url=src["url"], upstream_commit=src["commit"], license=src["licence"],
                           license_sha256=digest(license_file), layers=row["copper_layers"],
                           catalog_drc_errors=row["ref_drv"], catalog_opens=row["ref_open"]))
    return boards


def process(job):
    from windows import BoardWindows, local_alternatives

    row, out, amount, rd_seed, implementation = job
    amount = row.get("windows", amount)
    path = Path(row["board"])
    sources = {p.suffix: digest(p) for p in (path, path.with_suffix(".kicad_pro"), path.with_suffix(".kicad_dru"))
               if p.is_file()}
    if row.get("schematic"):
        schematic = Path(row["schematic"])
        files = sorted({schematic, *schematic.parent.glob("*.kicad_sch"), *schematic.parent.glob("*.sch")})
        sources["schematics"] = {f.name: digest(f) for f in files}
    if row.get("schematic_netlist"):
        sources["schematic_netlist"] = digest(Path(row["schematic_netlist"]))
    key = sha256(repr((row, sources, amount, rd_seed, implementation)).encode()).hexdigest()
    location = out / (row["id"] + ".json")
    if location.exists():
        prior = read(location)
        if prior["key"] == key:
            return prior
    start = perf_counter()
    try:
        layout = BoardWindows(path)
        rd = np.random.default_rng(seed_for(f"{row['id']}:{rd_seed}"))
        closure = layout.board.GetDesignSettings()
        pro = path.with_suffix(".kicad_pro")
        classes = read(pro).get("net_settings", {}).get("classes", []) if pro.exists() else []
        clearance = next((item.get("clearance", 0) for item in classes if item.get("name") == "Default"), 0)
        # One scalar local floor is a screen. Project-loaded KiCad evaluates
        # the complete per-net and custom-rule constraints independently.
        floor = max(.02, closure.m_MinClearance/1e6, clearance)
        context = {}
        if row.get("mode") == "bga":
            from bga_context import escape_groups, schematic_pins, supplied_pins

            pins = {}
            if row.get("schematic"):
                try:
                    pins, context["schematic_receipt"] = schematic_pins(row["schematic"], out.parent / "netlists")
                except (RuntimeError, ValueError, OSError) as exc:
                    context["schematic_error"] = str(exc)
            if not pins and row.get("schematic_netlist"):
                pins, context["schematic_receipt"] = supplied_pins(row["schematic_netlist"])
            groups, context["packages"] = escape_groups(
                layout, amount, rd, pins, min_balls=row.get("min_balls", 300),
                route_context=row.get("route_context", False),
            )
            context["pin_source"] = "schematic and PCB" if pins else "PCB pads"
        else:
            groups = [(kind, group, {}) for kind, group in layout.span_groups(amount, rd)]
        cases = []
        for index, (kind, group, details) in enumerate(groups):
            include_reference = index % 3 == 0
            options = local_alternatives(
                layout, group, floor, rd, include_reference,
                short_escape=row.get("route_context", False),
                max_join_deg=30.0 if row.get("route_context", False) and kind == "pair" else None,
            )
            order = rd.permutation(len(options))
            cases.append(dict(id=f"{row['id']}~{index:02d}", kind=kind, nets=[t.net for t in group],
                              signal_layer=layout.board.GetLayerName(layout.layers[group[0].layer]),
                              clearance_floor_mm=floor, pins=details, options=[options[i] for i in order]))
        report = row | dict(key=key, source_hashes=sources, placement_fingerprint=layout.placement_fingerprint,
                            elapsed_seconds=perf_counter()-start, cases=cases) | context
    except (ValueError, RuntimeError, AttributeError, OSError) as exc:
        report = row | dict(key=key, source_hashes=sources, error=f"{type(exc).__name__}: {exc}", cases=[])
    write(location, report)
    return report


def partitions(boards, seed):
    """Bind related upstream projects and identical placed layouts to one split."""
    groups = {r["family"]: r["family"] for r in boards}

    def root(family):
        while groups[family] != family:
            family = groups[family]
        return family

    placement_owners = {}
    for board in boards:
        family = board["family"]
        for fingerprint in ("board:"+board["source_hashes"][".kicad_pcb"],
                            "placement:"+board["placement_fingerprint"]):
            previous = placement_owners.setdefault(fingerprint, family)
            a, b = sorted((root(family), root(previous)))
            groups[b] = a
    preferred = {}
    for row in boards:
        family = root(row["family"])
        if "assigned_split" in row:
            selected = row["assigned_split"]
            if selected not in ("train", "validation", "test") or preferred.setdefault(family, selected) != selected:
                raise ValueError(f"Conflicting assigned splits for {family}")
    return {row["id"]: (root(row["family"]), preferred.get(root(row["family"]), partition(root(row["family"]), seed)))
            for row in boards}


def partition(family, seed):
    bucket = seed_for(f"cec-route-windows:{seed}:{family}") % 100
    return "train" if bucket < 74 else "validation" if bucket < 86 else "test"


def package(results, out, split_seed):
    from geometry import FEATURES

    usable = [b for b in results if b["cases"]]
    division = partitions(usable, split_seed)
    datasets = defaultdict(list)
    boards = []
    for row in results:
        record = {key: value for key, value in row.items() if key not in ("cases", "key")}
        record["windows"] = len(row["cases"])
        if row["cases"]:
            split_key, split = division[row["id"]]
            record.update(split=split, split_family=split_key)
            datasets[split].extend((c, record) for c in row["cases"])
        boards.append(record)
    data = {"features": np.asarray(FEATURES)}
    summary = {}
    for split, pairs in sorted(datasets.items()):
        cases, placement = zip(*pairs)
        data[split+"_x"] = np.array([[opt["x"] for opt in c["options"]] for c in cases], np.float32)
        data[split+"_grade"] = np.array([[opt["grade"] for opt in c["options"]] for c in cases], np.float32)
        data[split+"_allowed"] = np.array([[opt["passes_local_geometry"] for opt in c["options"]] for c in cases])
        data[split+"_kind"] = np.array([c["kind"] for c in cases])
        data[split+"_case"] = np.array([c["id"] for c in cases])
        data[split+"_family"] = np.array([b["split_family"] for b in placement])
        data[split+"_domain"] = np.array([b.get("mode", "general") for b in placement])
        data[split+"_quality"] = np.array([[opt["quality_cost"] for opt in c["options"]] for c in cases], np.float32)
        summary[split] = dict(boards=len({b["id"] for b in placement}), families=len(set(data[split+"_family"])),
                              windows=len(cases), choices=data[split+"_allowed"].size,
                              by_kind=dict(Counter(data[split+"_kind"])),
                              windows_with_legal_choice=int(data[split+"_allowed"].any(axis=1).sum()),
                              by_domain=dict(Counter(data[split+"_domain"])),
                              clean_reference_boards=len({b["id"] for b in placement if b["catalog_drc_errors"]==0}))
    for left in datasets:
        for right in datasets:
            if left != right:
                assert not set(data[left+"_family"]) & set(data[right+"_family"])
    np.savez_compressed(out / "route-windows.npz", **data)
    write(out / "manifest.json", dict(schema="cec.route-windows.v1", geometry_label="local copper clearance screen",
                                       split_seed=split_seed, stats=summary, boards=boards,
                                       corpus_sha256=digest(out / "route-windows.npz")))
    print(json.dumps(summary), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--pcb-corpus", type=Path)
    source.add_argument("--boards", type=Path, help="JSON list following the documented board catalog fields")
    parser.add_argument("--extra-boards", type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--windows-per-board", type=int, default=10)
    parser.add_argument("--seed", type=int, default=620014)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    per_board = args.out / "boards"
    per_board.mkdir(exist_ok=True)
    rows = catalog(args.pcb_corpus) if args.pcb_corpus else read(args.boards)
    if args.extra_boards:
        rows.extend(read(args.extra_boards))
    if len({r["id"] for r in rows}) != len(rows) or any(Path(r["id"]).name != r["id"] for r in rows):
        raise ValueError("Board catalog IDs must be unique directory-safe names")
    folder = Path(__file__).resolve().parent
    code = tuple(digest(folder / name) for name in
                 ("corpus.py", "geometry.py", "windows.py", "native_geometry.py", "bga_context.py"))
    jobs = [(r, per_board, args.windows_per_board, args.seed, code) for r in rows]
    start = perf_counter()
    with ProcessPoolExecutor(args.workers) as pool:
        futures = pool.map(process, jobs)
        results = []
        for i, row in enumerate(futures, start=1):
            results.append(row)
            if row.get("error") or not row["cases"] or i%25 == 0:
                print(i, row["id"], row.get("error", f"{len(row['cases'])} windows"), flush=True)
    package(results, args.out, args.seed)
    print(f"Elapsed {perf_counter()-start:.2f} seconds", flush=True)


if __name__ == "__main__":
    main()
