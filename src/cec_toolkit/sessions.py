"""Project-independent, content-addressed private board revisions with atomic optimistic writes."""

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import uuid

from .paths import native_path, project_files, sha


def _git_env(index=None):
    env = os.environ.copy()
    # Never inherit the parent checkout's index, redirects or work tree.
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        env.pop(key, None)
    if index:
        env["GIT_INDEX_FILE"] = str(index)
    for role in ("AUTHOR", "COMMITTER"):
        env[f"GIT_{role}_NAME"] = "CEC private board session"
        env[f"GIT_{role}_EMAIL"] = "session@localhost"
    return env


def git(store, *args, data=None, index=None, binary=False):
    result = subprocess.run(
        ["git", "--git-dir", str(store), *map(str, args)],
        input=data, capture_output=True,
        env=_git_env(index), stdin=subprocess.DEVNULL if data is None else None,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip())
    return result.stdout if binary else result.stdout.decode().strip()


def parent_dir(workspace):
    return workspace / ".cec" / "board-edits"


def store_for(workspace, session):
    if not re.fullmatch(r"[0-9a-f]{32}", session):
        raise ValueError("Invalid board session ID")
    store = parent_dir(workspace) / session / "objects.git"
    if not (store.parent / "session.json").is_file():
        raise ValueError("Unknown board session")
    return store


def revision(store, key=None):
    if key is None:
        return git(store, "rev-parse", "refs/heads/work")
    if not re.fullmatch(r"[0-9a-f]{40}", key) or git(store, "cat-file", "-t", key) != "commit":
        raise ValueError("Unknown board revision")
    return key


def meta(store, key):
    return json.loads(git(store, "show", "-s", "--format=%B", key))


def update(store, candidate, expected):
    try:
        git(store, "update-ref", "refs/heads/work", candidate, expected or "0" * 40)
    except ValueError as exc:
        raise ValueError(
            "The working revision advanced. Inspect the new head before applying this edit."
        ) from exc


def publish(store, tree, expected, record):
    if expected and git(store, "rev-parse", expected + "^{tree}") == tree:
        update(store, expected, expected)
        return expected
    message = json.dumps(record, ensure_ascii=True, sort_keys=True).encode()
    key = git(store, "commit-tree", tree, *(["-p", expected] if expected else []), data=message)
    update(store, key, expected)
    return key


def save_tree(store, files, expected=None):
    """Hash native bytes without Git filters. Only publish when all inputs stay stable."""
    entries = sorted(files.items())
    for name, _ in entries:
        rel = Path(name)
        if rel.is_absolute() or any(x in (".git", "..") for x in rel.parts):
            raise ValueError(f"Invalid project member {name}")

    def signature():
        return [(p.stat().st_size, p.stat().st_mtime_ns) for _, p in entries]

    before = signature()
    ids = []
    for start in range(0, len(entries), 128):
        ids.extend(
            git(
                store,
                "hash-object",
                "--no-filters",
                "-w",
                "--",
                *(p for _, p in entries[start : start + 128]),
            ).splitlines()
        )
    if signature() != before or len(ids) != len(entries):
        raise ValueError("A project file changed during capture")
    with tempfile.TemporaryDirectory(dir=store.parent) as stage:
        index = Path(stage) / "index"
        if expected:
            git(store, "read-tree", expected, index=index)
        records = b"".join(
            b"100644 " + oid.encode() + b"\t" + os.fsencode(name) + b"\0"
            for (name, _), oid in zip(entries, ids)
        )
        git(store, "update-index", "-z", "--index-info", data=records, index=index)
        return git(store, "write-tree", index=index)


def check_native(board):
    import pcbnew
    import cec_swig_guard

    cec_swig_guard.pin()
    if board.suffix != ".kicad_pcb" or not board.is_file():
        raise ValueError("A saved .kicad_pcb file is required")
    obj = pcbnew.LoadBoard(str(board))
    if not obj or obj.GetCopperLayerCount() < 1:
        raise ValueError("KiCad could not reopen this board")


def begin(workspace, args, out):
    source = native_path(args["board"], workspace)
    check_native(source)
    source_sha = sha(source)
    if args.get("expected_sha256", source_sha) != source_sha:
        raise ValueError("The board differs from the supplied SHA-256")
    paths, external = project_files(source, args.get("extra_files", []))
    session = uuid.uuid4().hex
    directory = parent_dir(workspace) / session
    directory.mkdir(parents=True)
    store = directory / "objects.git"
    git(store, "init", "--bare", "--object-format=sha1", str(store))
    from .paths import captured_files
    files = captured_files(source, paths, native_path(args["design_profile"], workspace)
                           if "design_profile" in args else None)
    tree = save_tree(store, files)
    if sha(source) != source_sha:
        raise ValueError("The input board changed during intake")
    info = dict(
        board=source.name,
        board_sha256=source_sha,
        intent=args["intent"],
        external_references=external,
    )
    key = publish(store, tree, None, info)
    info.update(session=session, source=str(source), baseline=key)
    temporary = directory / "intake.tmp"
    temporary.write_text(json.dumps(info))
    temporary.replace(directory / "session.json")
    return dict(
        session=session,
        revision=key,
        source_sha256=source_sha,
        files=len(files),
        design_intent={name: sha(path) for name, path in files.items()
                       if name in ("pcb-intent.json", "pipeline-policy.json")},
        external_references=external,
        state="private_draft",
    )


def snapshot(workspace, args, out, *, via_intents=None):
    store = store_for(workspace, args["session"])
    expected = revision(store, args["expected_revision"])
    if revision(store) != expected:
        raise ValueError("Stale board revision. Read the current head.")
    board = native_path(args["board"], workspace)
    check_native(board)
    current = meta(store, expected)
    digest = sha(board)
    if args.get("replace_family", False):
        paths, external = project_files(board, args.get("extra_files", []))
        from .paths import captured_files
        files = captured_files(board, paths)
        required = {"pcb-intent.json", "pipeline-policy.json"}.intersection(
            git(store, "ls-tree", "--name-only", expected).splitlines())
        if required - files.keys():
            raise ValueError("Replacement project would silently lose captured design intent")
        tree = save_tree(store, files)
        name = board.name
    else:
        if args.get("extra_files"):
            raise ValueError("Set replace_family to include companion files in the snapshot")
        name, external = current["board"], current["external_references"]
        tree = save_tree(store, {name: board}, expected)
    if sha(board) != digest:
        raise ValueError("The candidate board changed during capture")
    key = publish(
        store,
        tree,
        expected,
        dict(
            board=name,
            board_sha256=digest,
            intent=args["intent"],
            external_references=external,
            local_pofv_vias=current.get("local_pofv_vias", [])
            if via_intents is None
            else via_intents,
        ),
    )
    return dict(
        session=args["session"],
        revision=key,
        parent=expected,
        board_sha256=digest,
        state="private_draft",
    )


def materialize(store, key, directory):
    directory.mkdir(parents=True, exist_ok=False)
    entries = git(store, "ls-tree", "-rz", key, binary=True).split(b"\0")
    # cat-file streams one file at a time, bypassing checkout filters and global attributes.
    with subprocess.Popen(
        ["git", "--git-dir", str(store), "cat-file", "--batch"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env=_git_env(),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as reader:
        try:
            for entry in filter(None, entries):
                head, name = entry.split(b"\t", 1)
                mode, kind, oid = head.split()
                rel = Path(os.fsdecode(name))
                if mode != b"100644" or kind != b"blob" or rel.is_absolute() or ".." in rel.parts:
                    raise ValueError("Unexpected object in private board tree")
                reader.stdin.write(oid + b"\n")
                reader.stdin.flush()
                actual, typ, size = reader.stdout.readline().split()
                if actual != oid or typ != b"blob":
                    raise ValueError("Unreadable board object")
                path = directory / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as stream:
                    remaining = int(size)
                    while remaining:
                        chunk = reader.stdout.read(min(remaining, 1024 * 1024))
                        if not chunk:
                            raise ValueError("Truncated board object")
                        stream.write(chunk)
                        remaining -= len(chunk)
                if reader.stdout.read(1) != b"\n":
                    raise ValueError("Invalid Git object framing")
        finally:
            reader.stdin.close()
    board = directory / meta(store, key)["board"]
    if sha(board) != meta(store, key)["board_sha256"]:
        raise ValueError("Materialized board failed its native SHA-256 check")
    return board


def open_copy(workspace, args, out):
    store = store_for(workspace, args["session"])
    key = revision(store, args.get("revision"))
    board = materialize(store, key, out / "project")
    return dict(
        session=args["session"],
        revision=key,
        board=str(board),
        board_sha256=sha(board),
        state="private_draft",
    )


def history(workspace, args, out):
    store = store_for(workspace, args["session"])
    head = revision(store)
    keys = git(store, "rev-list", "--max-count", str(args.get("limit", 20)), head).splitlines()
    return dict(
        session=args["session"],
        revision=head,
        revisions=[dict(revision=k, **meta(store, k)) for k in keys],
    )


def restore(workspace, args, out):
    store = store_for(workspace, args["session"])
    expected = revision(store, args["expected_revision"])
    target = revision(store, args["revision"])
    tree = git(store, "rev-parse", target + "^{tree}")
    record = meta(store, target)
    record.update(intent=args["intent"], restored_from=target)
    key = publish(store, tree, expected, record)
    return dict(session=args["session"], revision=key, restored_from=target, state="private_draft")


def list_sessions(workspace, args, out):
    directory = parent_dir(workspace)
    rows = []
    for path in sorted(
        directory.glob("*/session.json"), key=lambda p: p.stat().st_mtime_ns, reverse=True
    )[: args.get("limit", 32)]:
        info = json.loads(path.read_text())
        rows.append(
            dict(
                session=info["session"],
                board=info["board"],
                intent=info["intent"],
                revision=revision(path.parent / "objects.git"),
                baseline=info["baseline"],
            )
        )
    return {"sessions": rows}
