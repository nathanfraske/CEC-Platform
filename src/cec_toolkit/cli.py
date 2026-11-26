"""Discover board tools, run typed operations directly or start the MCP server."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
from .catalog import TOOLS, describe
from .paths import native_path
from .runtime import doctor, invoke


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--workspace",
        type=Path,
        default=Path(os.environ.get("CEC_BOARD_WORKSPACE", ".")),
        help="Project-relative inputs and .cec private run storage",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor")
    sub.add_parser("serve")
    ls = sub.add_parser("list")
    ls.add_argument("topic", nargs="?")
    desc = sub.add_parser("describe")
    desc.add_argument("tool", choices=TOOLS)
    run = sub.add_parser("run")
    run.add_argument("tool", choices=TOOLS)
    src = run.add_mutually_exclusive_group()
    src.add_argument("--json", default="{}")
    src.add_argument("--request", type=Path, help="JSON argument file; use - to read stdin")
    a = parser.parse_args()
    a.workspace = native_path(a.workspace, Path.cwd())
    try:
        if a.cmd == "serve":
            from .server import serve

            asyncio.run(serve(a.workspace))
            return 0
        elif a.cmd == "list":
            value = [
                dict(name=t.name, topic=t.topic, description=t.description)
                for t in TOOLS.values()
                if not a.topic or a.topic == t.topic
            ]
        elif a.cmd == "describe":
            value = describe(TOOLS[a.tool])
        elif a.cmd == "doctor":
            value = doctor()
        else:
            raw = (
                a.json
                if a.request is None
                else (sys.stdin.read() if str(a.request) == "-" else a.request.read_text())
            )
            value = invoke(a.tool, json.loads(raw), a.workspace)
        print(json.dumps(value, indent=2, allow_nan=False))
        return 1 if isinstance(value, dict) and value.get("ok") is False else 0
    except (ValueError, OSError, KeyError, ImportError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 2
    except Exception as exc:
        from jsonschema import ValidationError

        if isinstance(exc, ValidationError):
            print(json.dumps({"ok": False, "error": exc.message}), file=sys.stderr)
            return 2
        raise
