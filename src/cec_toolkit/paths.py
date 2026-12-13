"""Resolve user paths and snapshot the KiCad files needed to reopen a board."""

import hashlib
import os
from pathlib import Path
import re


def native_path(value, base):
    text = str(value)
    if (
        os.name == "posix"
        and re.match(r"^[A-Za-z]:[\\/]", text)
        and "WSL_DISTRO_NAME" in os.environ
    ):
        text = "/mnt/" + text[0].lower() + "/" + text[3:].replace("\\", "/")
    result = Path(text).expanduser()
    return (result if result.is_absolute() else base / result).resolve()


def sha(path):
    with Path(path).open("rb") as stream:
        return (
            hashlib.file_digest(stream, "sha256").hexdigest()
            if hasattr(hashlib, "file_digest")
            else _stream_sha(stream)
        )


def _stream_sha(stream):
    digest = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(block)
    return digest.hexdigest()


SHEETS = re.compile(r'\(property\s+"Sheet\s*file"\s+"((?:\\.|[^"\\])*)"', re.I)
URIS = re.compile(r'\(uri\s+"((?:\\.|[^"\\])*)"')
MODELS = re.compile(r'\(model\s+"((?:\\.|[^"\\])*)"')


def product_policy(board):
    """Only a direct product candidate inherits a parent policy, never a filename match."""
    root = board.resolve().parent
    policy = root / "pipeline-policy.json"
    if policy.is_file():
        return policy
    if root.name == "candidate":
        path = root.parent / "pipeline-policy.json"
        if path.is_file():
            import json
            definition = json.loads(path.read_text(encoding="utf-8-sig"))
            if definition.get("board") == root.parent.name:
                return path
    return None


def captured_files(board, files, profile=None):
    result = {p.relative_to(board.parent).as_posix(): p for p in files}
    policy = product_policy(board)
    if policy:
        result["pipeline-policy.json"] = policy
    if profile:
        if "pcb-intent.json" in result and sha(profile) != sha(result["pcb-intent.json"]):
            raise ValueError("A different project intent already exists beside the board")
        result["pcb-intent.json"] = profile
    return result


def project_files(board, extra=()):
    """Follow local hierarchy, library tables and models. Keep external references visible."""
    board = board.resolve(strict=True)
    if board.suffix != ".kicad_pcb":
        raise ValueError("Choose a .kicad_pcb board")
    root = board.parent
    files, external = set(), set()
    todo = [
        board,
        *(
            p
            for p in (board.with_suffix(ext) for ext in (".kicad_pro", ".kicad_dru", ".kicad_sch"))
            if p.is_file()
        ),
        *(root / n for n in ("fp-lib-table", "sym-lib-table") if (root / n).is_file()),
        *(root / n for n in ("pour-fill-profile.json", "pcb-review-profile.json", "return-profile.json", "pcb-intent.json", "pipeline-policy.json") if (root / n).is_file()),
    ]

    def add(text, relative):
        value = text.replace(r"\"", '"').replace(r"\\", "\\").replace("${KIPRJMOD}", str(root))
        if "${" in value or "://" in value:
            external.add(text)
            return
        path = (relative / value).resolve()
        if not path.is_relative_to(root) or not path.exists():
            external.add(text)
        elif path.is_dir() and path.suffix == ".pretty":
            todo.extend(sorted(path.glob("*.kicad_mod")))
        elif path.is_file():
            todo.append(path)

    for value in extra:
        path = native_path(value, root)
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError(f"An extra project file must exist under the board directory: {value}")
        todo.append(path)
    while todo:
        path = todo.pop()
        if path in files:
            continue
        files.add(path)
        if path.suffix == ".kicad_sch":
            for value in SHEETS.findall(path.read_text(encoding="utf-8")):
                add(value, path.parent)
        elif path.name in ("fp-lib-table", "sym-lib-table"):
            for value in URIS.findall(path.read_text(encoding="utf-8")):
                add(value, root)
        elif path.suffix in (".kicad_pcb", ".kicad_mod"):
            for value in MODELS.findall(path.read_text(encoding="utf-8")):
                add(value, root)
    return sorted(files), sorted(external)
