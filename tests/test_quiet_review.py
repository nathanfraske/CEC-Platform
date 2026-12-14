"""Review workers must stay headless and preserve pipe, log and exit semantics."""

import hashlib
import json
import subprocess
import sys

import pytest

from cec_toolkit import receiving, sessions


def test_headless_native_success_and_error_keep_logs(tmp_path, monkeypatch):
    calls = []
    run = subprocess.run

    def observed(*args, **kwargs):
        calls.append(kwargs.get("creationflags"))
        return run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", observed)
    log = tmp_path / "native.log"
    probe = "print('native output')"
    if sys.platform == "win32":
        probe += (
            "\nimport ctypes as c"
            "\nwindow = c.windll.kernel32.GetConsoleWindow"
            "\nwindow.restype = c.c_void_p"
            "\nvisible = c.windll.user32.IsWindowVisible"
            "\nvisible.argtypes = [c.c_void_p]"
            "\nassert not visible(window())"
        )
    receiving.run_native([sys.executable, "-c", probe], log)
    assert "native output" in log.read_text()
    with pytest.raises(ValueError, match="failed \\(7\\).*diagnostic"):
        receiving.run_native(
            [sys.executable, "-c", "import sys; print('diagnostic', file=sys.stderr); sys.exit(7)"],
            log,
        )
    assert calls == [getattr(subprocess, "CREATE_NO_WINDOW", 0)] * 2


def test_private_git_keeps_binary_input_and_no_console(tmp_path, monkeypatch):
    store = tmp_path / "store"
    calls = []
    popen = subprocess.Popen

    def observed(*args, **kwargs):
        calls.append(kwargs.get("creationflags"))
        return popen(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", observed)
    sessions.git(store, "init", "--bare", "--quiet")
    binary = b"\0first\nsecond\xff"
    oid = sessions.git(store, "hash-object", "-w", "--stdin", data=binary)
    tree = sessions.git(store, "mktree", data=f"100644 blob {oid}\tboard.bin\n".encode())
    destination = tmp_path / "copy"
    metadata = json.dumps({"board": "board.bin", "board_sha256": hashlib.sha256(binary).hexdigest()})
    key = sessions.git(store, "commit-tree", tree, "-m", metadata)
    sessions.materialize(store, key, destination)
    assert (destination / "board.bin").read_bytes() == binary
    assert len(calls) >= 5 and all(f == getattr(subprocess, "CREATE_NO_WINDOW", 0) for f in calls)
