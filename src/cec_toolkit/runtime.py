"""Typed argument expansion and isolated native workers shared by CLI and MCP."""

from collections import Counter
import importlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid

from .catalog import TOOLS
from .paths import native_path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"


def validate(tool, args):
    from jsonschema import Draft202012Validator

    Draft202012Validator(tool.schema()).validate(args)


def expand(tool, args, out, workspace):
    resolved = {}
    for param in tool.params:
        if param.name not in args:
            continue
        value = args[param.name]
        if param.kind == "file":
            value = native_path(value, workspace)
            if not value.is_file():
                raise ValueError(f"Missing {param.name}: {value}")
        if param.kind == "files":
            value = [native_path(v, workspace) for v in value]
            for path in value:
                if not path.is_file():
                    raise ValueError(f"Missing {param.name}: {path}")
        resolved[param.name] = value
    argv = []
    for token in tool.args:
        if token.startswith("--") and ":$" in token:
            flag, key = token.split(":$")
            if key not in resolved:
                continue
            values = resolved[key] if isinstance(resolved[key], list) else [resolved[key]]
            argv.extend([flag, *map(str, values)])
        elif token.startswith("?--"):
            flag, key = token[1:].split(":$")
            if resolved.get(key):
                argv.append(flag)
        elif token.startswith("$"):
            val = resolved[token[1:]]
            argv.extend(map(str, val) if isinstance(val, list) else [str(val)])
        elif token.startswith("@"):
            name = token[1:]
            if name == "board":
                path = out / resolved["board"].name
            elif name == "dir":
                path = out / "candidate"
            elif name == "report":
                path = out / tool.report
            else:
                path = out / name
            argv.append(str(path))
        else:
            argv.append(token)
    return argv


def doctor():
    import importlib.metadata as md
    import importlib.util as util

    def version(name):
        try:
            return md.version(name)
        except md.PackageNotFoundError:
            return None

    kicad = shutil.which("kicad-cli")
    build = (
        subprocess.run(
            [kicad, "--version"], capture_output=True, text=True, stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout.strip()
        if kicad
        else None
    )
    return dict(
        repository=str(ROOT),
        python=sys.executable,
        kicad_cli=kicad,
        kicad_version=build,
        pcbnew=util.find_spec("pcbnew") is not None,
        packages={n: version(n) for n in ("numpy", "scipy", "shapely", "jsonschema", "mcp")},
        optional_thermal_mesh={n: version(n) for n in ("triangle", "cvxopt", "pyamg")},
        git=shutil.which("git"),
        operations=len(TOOLS),
    )


def run_leaf(tool, args, out, workspace):
    if tool.program.startswith("@"):
        module, fn = tool.program[1:].split(".")
        return getattr(importlib.import_module("cec_toolkit." + module), fn)(workspace, args, out)
    if tool.program.startswith("module:"):
        cmd = [sys.executable, "-m", tool.program[7:]]
    elif tool.program == "kicad-cli":
        cmd = ["kicad-cli"]
    else:
        cmd = [sys.executable, str(SCRIPTS / tool.program)]
    argv = expand(tool, args, out, workspace)
    with (out / "tool.log").open("wb") as log:
        result = subprocess.run(
            [*cmd, *argv], stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            cwd=workspace, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    # A negative fill comparison is a valid engineering observation with a report.
    if result.returncode and not (
        tool.name == "via_fill_compare"
        and result.returncode == 1
        and (out / "report.json").is_file()
    ):
        raise ValueError(
            f"{tool.name} exited {result.returncode}: "
            + (out / "tool.log").read_text(errors="replace")[-1600:]
        )
    if tool.report:
        report = out / tool.report
        if not report.is_file():
            raise ValueError(f"The native tool produced no {tool.report}")
        raw = json.loads(report.read_text())
        keys = (
            "native_sha256",
            "board_sha256",
            "candidate_sha256",
            "counts",
            "all_paths_measured",
            "modeled_closure_possible",
            "ok",
            "status_counts",
            "within_intent",
            "schema",
            "format",
            "summary",
        )
        summary = {
            key: raw[key]
            for key in keys
            if isinstance(raw, dict) and key in raw and len(json.dumps(raw[key])) < 3500
        }
        if tool.name == "schematic_erc":
            summary["violations_by_severity"] = dict(
                Counter(
                    v.get("severity", "unknown")
                    for sheet in raw["sheets"]
                    for v in sheet["violations"]
                )
            )
        return {"report": str(report), "summary": summary}
    if tool.name in ("bus_spine", "bus_allocate"):
        path = out / "candidate" / ("spine.json" if tool.name == "bus_spine" else "allocation.json")
        report = json.loads(path.read_text())
        findings = report.get("native_drc")
        return dict(
            board=str(out / "candidate" / native_path(args["board"], workspace).name),
            report=str(path),
            state=report.get(
                "state",
                "private_draft_with_findings"
                if findings and any(findings.values())
                else "candidate",
            ),
            native_drc=findings,
            counts=report["after_counts"],
        )
    return {}


def invoke(name, args, workspace):
    tool = TOOLS[name]
    validate(tool, args)
    workspace = Path(workspace).resolve(strict=True)
    if not workspace.is_dir():
        raise ValueError("A workspace directory is required")
    parent = workspace / ".cec" / "board-runs"
    parent.mkdir(parents=True, exist_ok=True)
    run = parent / (name + "-" + uuid.uuid4().hex)
    run.mkdir()
    request = run / "request.json"
    request.write_text(json.dumps(args, indent=2))
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        [str(ROOT / "src"), str(SCRIPTS), env.get("PYTHONPATH", "")]
    )
    start = time.monotonic()
    with (run / "worker.log").open("wb") as log:
        result = subprocess.run(
            [sys.executable, "-m", "cec_toolkit.worker", name, str(workspace), str(run)],
            # The worker reads request.json. An inherited console handle can be
            # invalid on Windows when the calling host captures or closes stdin.
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    observed = run / "result.json"
    if not observed.is_file():
        result_data = {
            "ok": False,
            "error": f"Native worker exited {result.returncode}: "
            + (run / "worker.log").read_text(errors="replace")[-1600:],
        }
    else:
        result_data = json.loads(observed.read_text())
    result_data.update(
        tool=name,
        directory=str(run),
        elapsed_s=round(time.monotonic() - start, 3),
        release_authority=False,
    )
    files = sorted(
        str(p.relative_to(run))
        for p in run.rglob("*")
        if p.is_file()
        and p.name not in ("worker.log", "request.json", "result.json", "receipt.json")
        and "source" not in p.relative_to(run).parts
    )
    result_data["artifact_count"] = len(files)
    result_data["artifacts"] = files[:24]
    receipt = run / "receipt.json"
    receipt.write_text(json.dumps(result_data, indent=2, allow_nan=False) + "\n")
    result_data["receipt"] = str(receipt)
    return result_data
