"""Real Windows handles and handoff, without starting yt-rec or using live data."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid

import pytest

from yt_rec import updates


pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="real Windows process handles")


def _child(code="import sys; sys.stdin.buffer.readline()", *arguments):
    return subprocess.Popen(
        [sys.executable, "-B", "-c", code, *map(str, arguments)],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _finish(process):
    # Every child exits by its own stdin contract, never by terminate()/kill().
    process.communicate(input=b"\n", timeout=5)
    assert process.returncode == 0


def test_windows_handle_pins_creation_and_observes_natural_exit():
    child = _child()
    pinned = duplicate = None
    try:
        pinned = updates.WindowsProcess(child.pid)
        assert pinned.created > 0
        assert not pinned.exited()
        duplicate = updates.WindowsProcess(child.pid, pinned.created)
        assert duplicate.created == pinned.created
        assert not duplicate.exited()
        _finish(child)
        assert pinned.exited()
        assert duplicate.exited()
    finally:
        if child.poll() is None:
            _finish(child)
        if duplicate is not None:
            duplicate.close()
        if pinned is not None:
            pinned.close()
            assert pinned.handle is None


def test_windows_handle_rejects_a_different_process_generation():
    child = _child()
    pinned = None
    try:
        pinned = updates.WindowsProcess(child.pid)
        with pytest.raises(updates.UpdateError):
            updates.WindowsProcess(child.pid, pinned.created + 1)
        assert not pinned.exited()
    finally:
        _finish(child)
        if pinned is not None:
            pinned.close()


def test_windows_handoff_waits_for_exit_then_activates_acknowledged_child(tmp_path, monkeypatch):
    base = tmp_path / "updates"
    commit = "a" * 40
    candidate = base / "versions" / commit
    (candidate / "src/yt_rec").mkdir(parents=True)
    (candidate / "src/yt_rec/app.py").touch()
    (candidate / ".venv/Lib/site-packages").mkdir(parents=True)
    updates._write(candidate / "prepared.json", {"commit": commit, "repository": updates.REPOSITORY})
    monkeypatch.setattr(updates, "update_directory", lambda: base)
    monkeypatch.setattr("yt_rec.instance.default_lock_path", lambda: tmp_path / "instance.lock")

    old = _child()
    pinned = updates.WindowsProcess(old.pid)
    nonce = uuid.uuid4().hex
    job = base / f"handoff-{nonce}.json"
    updates._write(job, {"nonce": nonce, "commit": commit, "pid": old.pid,
                         "created": pinned.created, "previous_root": str(tmp_path / "previous")})
    pinned.close()
    children = []
    errors = []
    launched = threading.Event()

    def launch(root, *, job, **_kwargs):
        assert root == candidate
        assert old.poll() == 0
        child = _child(
            "import json, os, pathlib, sys; "
            "job=pathlib.Path(sys.argv[1]); data=json.loads(job.read_text()); "
            "job.with_suffix('.ack').write_text(json.dumps({"
            "'nonce': data['nonce'], 'commit': data['commit'], 'pid': os.getpid()})); "
            "sys.stdin.buffer.readline()", job,
        )
        children.append(child)
        launched.set()
        return child

    def handoff():
        try:
            updates.run_handoff(job, launch=launch)
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=handoff, daemon=True)
    worker.start()
    try:
        deadline = time.monotonic() + 5
        while not job.with_suffix(".ready").exists() and not errors and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not errors
        assert job.with_suffix(".ready").is_file()
        updates._write(job.with_suffix(".go"), {"nonce": nonce})
        assert not launched.wait(0.1), "candidate started before the pinned old process exited"
        assert not (base / "active.json").exists()
        _finish(old)
        worker.join(timeout=8)
        assert not worker.is_alive()
        assert not errors
        assert len(children) == 1
        assert children[0].poll() is None
        assert json.loads((base / "active.json").read_text()) == {"commit": commit}
        assert json.loads((base / "last-result.json").read_text()) == {"ok": True, "commit": commit}
    finally:
        if old.poll() is None:
            _finish(old)
        for child in children:
            _finish(child)
        worker.join(timeout=5)
