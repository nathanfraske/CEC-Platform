"""Find existing board tools and library helpers without importing or executing them."""

import ast
import io
import re
import tokenize
from pathlib import Path

from .catalog import TOOLS

ROOT = Path(__file__).resolve().parents[2]
TOKEN = re.compile(r"[a-z0-9]+")
DIRECTORIES = ("scripts", "ops", "src/cec_pipeline", "src/cec_campaign", "src/cec_toolkit")
EXTENSIONS = {".py", ".sh", ".mjs", ".js", ".tcl"}
EXCLUDE = {"__init__.py", "conftest.py"}


def summary(path):
    with path.open(encoding="utf-8", errors="replace") as source:
        start = source.read(12000)
    if path.suffix == ".py":
        tokens = tokenize.generate_tokens(io.StringIO(start).readline)
        try:
            for token in tokens:
                if token.type in (tokenize.NL, tokenize.NEWLINE, tokenize.COMMENT):
                    continue
                if token.type == tokenize.STRING:
                    doc = ast.literal_eval(token.string)
                    if isinstance(doc, str) and doc.strip():
                        return " ".join(doc.strip().splitlines()[0].split())[:260]
                break
        except (tokenize.TokenError, SyntaxError, ValueError):
            pass
    else:
        for line in start.splitlines()[:12]:
            line = line.strip()
            if line.startswith(("#!", "/*", "// @")) or not line:
                continue
            if line.startswith(("#", "//")):
                return line.lstrip("#/ ").strip()[:260]
            break
    return ""


def search(workspace, args, out):
    import json

    terms = set(TOKEN.findall(args["query"].lower()))
    if not terms:
        raise ValueError("Supply at least one search word")
    entries = []

    def match(label, description, kind, **identity):
        name = set(TOKEN.findall(label.lower()))
        full = name | set(TOKEN.findall(description.lower()))
        if terms <= full:
            score = len(terms & name) * 3 + (2 if kind == "registered" else 0)
            entries.append(
                (score, dict(kind=kind, name=label, description=description, **identity))
            )

    for tool in TOOLS.values():
        match(tool.name, tool.topic + " " + tool.description, "registered", service="cec-board")
    for directory in DIRECTORIES:
        for path in sorted((ROOT / directory).rglob("*")):
            if path.suffix.lower() not in EXTENSIONS or path.name in EXCLUDE or not path.is_file():
                continue
            rel = path.relative_to(ROOT).as_posix()
            if "__pycache__" in path.parts or "node_modules" in path.parts:
                continue
            match(rel, summary(path), "repository_source", path=rel)
    entries.sort(key=lambda row: (-row[0], row[1]["name"]))
    results = [row for _, row in entries]
    (out / "matches.json").write_text(json.dumps(results, indent=2) + "\n")
    return dict(
        total=len(results),
        matches=results[: args.get("limit", 12)],
        report=str(out / "matches.json"),
    )
