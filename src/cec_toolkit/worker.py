"""Native workers run in independent interpreter processes; stdout stays off MCP transport."""

import json
from pathlib import Path
import sys
from .catalog import TOOLS
from .runtime import run_leaf


def main():
    name, workspace, directory = sys.argv[1:]
    out = Path(directory)
    try:
        data = run_leaf(
            TOOLS[name], json.loads((out / "request.json").read_text()), out, Path(workspace)
        )
        # Preserve full engineering results on disk and return a compact summary by default.
        if len(json.dumps(data, allow_nan=False)) > 14000:
            (out / "detail.json").write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")
            data = {k: v for k, v in data.items() if len(json.dumps(v)) < 1800}
            data["detail"] = str(out / "detail.json")
        result = {"ok": True, **data}
    except Exception as exc:
        import traceback

        traceback.print_exc()
        result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    (out / "result.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
