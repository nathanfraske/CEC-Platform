"""Run fresh KiCad DRC on isolated copies of all archived options."""

import argparse
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
from time import perf_counter

from fixtures import fixtures


def read(path):
    return json.loads(path.read_text())


def write(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n")


def digest(path):
    with path.open("rb") as stream:
        from hashlib import file_digest
        return file_digest(stream, sha256).hexdigest()


def capture(command, log):
    start = perf_counter()
    with log.open("w") as stream:
        proc = subprocess.run(command, stdout=stream, stderr=subprocess.STDOUT, timeout=180)
    if proc.returncode != 0:
        raise RuntimeError(f"Exit {proc.returncode}: {log}")
    return perf_counter() - start


def receive(job):
    option, case, fingerprint, dest, refill = job
    project = {}
    for suffix in (".kicad_pro", ".kicad_dru"):
        source = option.board.with_suffix(suffix)
        if not source.is_file():
            source = case.context / ("V7-SOM"+suffix)
        if source.is_file():
            project[suffix] = source
    return receive_board(option.board, dest, project, refill, fingerprint, "V7-SOM.kicad_pcb")


@lru_cache(maxsize=8)
def _tool(path, stat_key):
    return dict(path=str(path), sha256=digest(path),
                version=subprocess.check_output([str(path), "version"], text=True, timeout=30).strip())


def _evidence(checked, result):
    report = read(result)
    errors = [r["type"] for r in report["violations"] if r.get("severity") == "error"]
    opens = sum(r.get("severity") != "exclusion" for r in report["unconnected_items"])
    return dict(checked_sha256=digest(checked), drc_sha256=digest(result),
                checked_rules={suffix: digest(checked.with_suffix(suffix))
                               for suffix in (".kicad_pro", ".kicad_dru") if checked.with_suffix(suffix).is_file()},
                errors=len(errors), opens=opens, error_types=errors, kicad_version=report["kicad_version"])


def receive_board(board, dest, project, refill=True, fingerprint=None, filename=None):
    """Bind an independent native DRC run to an input board and rule files."""
    actual = digest(board)
    if fingerprint is not None and actual != fingerprint:
        raise ValueError("Source changed before native receive")
    dest.mkdir(parents=True, exist_ok=True)
    meta = dest / "receipt.json"
    checked = dest / (filename or board.name)
    settings = {suffix: {"path": str(source), "sha256": digest(source)} for suffix, source in project.items()}
    result = dest / "drc.json"
    if checked.resolve() == board.resolve() or checked.parent.resolve() != dest.resolve():
        raise ValueError("Native receive requires an isolated output copy")
    binary = Path(shutil.which("kicad-cli")).resolve()
    stat = binary.stat()
    flags = ["pcb", "drc", "--format", "json", "--all-track-errors", "--severity-all"]
    if refill:
        flags.extend(["--refill-zones", "--save-board"])
    identity = dict(source=str(board), source_sha256=actual, checked=str(checked), drc_report=str(result),
                    rules=settings, refill=refill, flags=flags, tool=_tool(binary, (stat.st_size, stat.st_mtime_ns)))
    if meta.is_file() and checked.is_file() and result.is_file():
        try:
            saved = read(meta)
            if isinstance(saved, dict) and all(saved.get(k) == v for k, v in
                                                (identity | _evidence(checked, result)).items()):
                return saved
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass  # Incomplete receipt or corrupt evidence. Reacquire both.
    shutil.copyfile(board, checked)
    for suffix in (".kicad_pro", ".kicad_dru"):
        target = checked.with_suffix(suffix)
        if suffix in project:
            shutil.copyfile(project[suffix], target)
        elif target.is_file():
            target.unlink()
    if digest(checked) != actual or any(digest(checked.with_suffix(s)) != row["sha256"]
                                         for s, row in settings.items()):
        raise ValueError("Native receive inputs changed during copy")
    result.unlink(missing_ok=True)
    seconds = capture([str(binary), *flags, "-o", str(result), str(checked)], dest / "drc.log")
    out = identity | _evidence(checked, result) | dict(drc_seconds=seconds)
    write(meta, out)
    print(dest.name, out["errors"], out["opens"], f"{seconds:.2f}s", flush=True)
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--workers", type=int, default=3)
    p.add_argument("--saved-fill", action="store_true", help="Use archive fill for a fast preliminary pass")
    a = p.parse_args()
    tasks, index = {}, {}
    for case in fixtures(a.root):
        group = index[case.name] = {}
        for option in case.variants:
            sha = digest(option.board)
            # Report per distinct source *and* fallback settings context.
            identity = (sha, str(case.context))
            dest = a.out / f"{case.name}-{option.name}"
            task = tasks.setdefault(identity, (option, case, sha, dest, not a.saved_fill))
            group[option.name] = str(task[3] / "receipt.json")
    with ThreadPoolExecutor(a.workers) as pool:
        list(pool.map(receive, tasks.values()))
    write(a.out / "index.json", index)


if __name__ == "__main__":
    main()
