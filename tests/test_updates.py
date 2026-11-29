from __future__ import annotations

import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QObject

from yt_rec import updates
from yt_rec.update_session import UpdateSession

COMMIT = "a" * 40
OLD = "b" * 40


def prepared(base, commit=COMMIT):
    root = updates.candidate_path(base, commit)
    (root / "src/yt_rec").mkdir(parents=True)
    (root / "src/yt_rec/app.py").touch()
    (root / ".venv/Lib/site-packages").mkdir(parents=True)
    updates._write(root / "prepared.json", {"commit": commit, "repository": updates.REPOSITORY})
    return root


def test_same_commit_never_installs_or_restarts(tmp_path, monkeypatch):
    command = Mock(return_value=f"{COMMIT}\trefs/heads/main")
    monkeypatch.setattr(updates, "_command", command)
    assert updates.prepare_update(tmp_path, COMMIT, tmp_path / "updates") is None
    assert command.call_count == 1
    assert not (tmp_path / "updates").exists()


@pytest.mark.parametrize("value", ["../evil", "A" * 40, "main", "a" * 39, None])
def test_candidate_commit_is_full_lowercase_sha(tmp_path, value):
    with pytest.raises(updates.UpdateError):
        updates.candidate_path(tmp_path, value)


def test_manifest_commit_and_repository_must_match(tmp_path):
    root = prepared(tmp_path)
    updates._write(root / "prepared.json", {"commit": OLD, "repository": updates.REPOSITORY})
    with pytest.raises(updates.UpdateError):
        updates.candidate(tmp_path, COMMIT)
    updates._write(root / "prepared.json", {"commit": COMMIT, "repository": "https://evil.invalid/repo"})
    with pytest.raises(updates.UpdateError):
        updates.candidate(tmp_path, COMMIT)


def test_staging_is_unique_and_only_verified_candidate_is_published(tmp_path, monkeypatch):
    base = tmp_path / "updates"
    orphan = base / ".staging-interrupted/source"
    orphan.mkdir(parents=True)
    (orphan / "installer-still-writing").write_text("keep")
    calls = []

    def command(args, **kwargs):
        calls.append((args, kwargs))
        if "ls-remote" in args:
            return f"{COMMIT}\trefs/heads/main"
        if "clone" in args:
            root = Path(args[-1])
            assert root != orphan and root.parent.parent == base
            (root / "src/yt_rec").mkdir(parents=True)
            (root / "src/yt_rec/app.py").touch()
        elif "rev-parse" in args:
            return COMMIT
        elif "sync" in args:
            stage = Path(args[args.index("--project") + 1])
            (stage / ".venv/Lib/site-packages").mkdir(parents=True)
            assert "--frozen" in args and "--no-install-project" in args
            assert "--no-python-downloads" in args
            assert kwargs["env"]["UV_PROJECT_ENVIRONMENT"] == str(stage / ".venv")
            assert "VIRTUAL_ENV" not in kwargs["env"] and "PYTHONHOME" not in kwargs["env"]
        elif "--smoke-test" in args:
            updates._write(Path(args[-1]), {"ok": True})
            assert kwargs["env"]["QT_QPA_PLATFORM"] == "offscreen"
            assert str(tmp_path / "running/src") not in kwargs["env"]["PYTHONPATH"]
        return ""

    monkeypatch.setattr(updates, "_command", command)
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(tmp_path / "running/.venv"))
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "running/.venv"))
    monkeypatch.setenv("PYTHONHOME", str(tmp_path / "running"))
    monkeypatch.setattr(updates.shutil, "which", lambda _: "uv.exe")
    assert updates.prepare_update(tmp_path / "running", OLD, base) == COMMIT
    assert updates.candidate(base, COMMIT).is_dir()
    assert (orphan / "installer-still-writing").read_text() == "keep"
    assert any("clone" in args and updates.REPOSITORY in args for args, _ in calls)


def test_failed_check_does_not_publish_or_change_active_pointer(tmp_path, monkeypatch):
    base = tmp_path / "updates"
    updates._write(base / "active.json", {"commit": OLD})

    def command(args, **kwargs):
        if "ls-remote" in args:
            return f"{COMMIT}\trefs/heads/main"
        if "clone" in args:
            Path(args[-1]).mkdir(parents=True)
            return ""
        if "rev-parse" in args:
            return OLD  # Main changed while cloning: never install the wrong snapshot.
        raise AssertionError("must not install after identity mismatch")

    monkeypatch.setattr(updates, "_command", command)
    with pytest.raises(updates.UpdateError, match="main"):
        updates.prepare_update(tmp_path / "source", OLD, base)
    assert not updates.candidate_path(base, COMMIT).exists()
    assert updates._json(base / "active.json") == {"commit": OLD}


@pytest.mark.parametrize("exit_code, routed", [(0, True), (1, False)])
def test_normal_redirect_does_not_erase_activation_on_duplicate_exit(tmp_path, monkeypatch, exit_code, routed):
    root = prepared(tmp_path)
    updates._write(tmp_path / "active.json", {"commit": COMMIT})
    monkeypatch.setattr(updates, "supported", lambda: True)
    monkeypatch.setattr(updates, "update_directory", lambda: tmp_path)
    monkeypatch.delenv("YT_REC_UPDATE_BYPASS", raising=False)
    process = Mock()
    process.wait.return_value = exit_code
    launch = Mock(return_value=process)
    monkeypatch.setattr(updates, "_launch", launch)
    assert updates.route_active([]) is routed
    launch.assert_called_once_with(root, argv=[])
    assert (tmp_path / "active.json").exists() is routed


def test_living_redirect_is_never_launched_twice(tmp_path, monkeypatch):
    prepared(tmp_path)
    updates._write(tmp_path / "active.json", {"commit": COMMIT})
    monkeypatch.setattr(updates, "supported", lambda: True)
    monkeypatch.setattr(updates, "update_directory", lambda: tmp_path)
    monkeypatch.delenv("YT_REC_UPDATE_BYPASS", raising=False)
    process = Mock()
    process.wait.side_effect = subprocess.TimeoutExpired("app", 2)
    launch = Mock(return_value=process)
    monkeypatch.setattr(updates, "_launch", launch)
    assert updates.route_active([])
    assert launch.call_count == 1
    assert (tmp_path / "active.json").exists()


def test_redirect_preserves_normal_gui_arguments(tmp_path, monkeypatch):
    root = prepared(tmp_path)
    updates._write(tmp_path / "active.json", {"commit": COMMIT})
    monkeypatch.setattr(updates, "supported", lambda: True)
    monkeypatch.setattr(updates, "update_directory", lambda: tmp_path)
    monkeypatch.delenv("YT_REC_UPDATE_BYPASS", raising=False)
    launch = Mock(return_value=Mock(wait=Mock(return_value=0)))
    monkeypatch.setattr(updates, "_launch", launch)
    assert updates.route_active(["--emit-interval-ms", "50"])
    launch.assert_called_once_with(root, argv=["--emit-interval-ms", "50"])


@pytest.fixture
def handoff(tmp_path, monkeypatch):
    root = prepared(tmp_path)
    previous = tmp_path / "original"
    (previous / "src/yt_rec").mkdir(parents=True)
    (previous / "src/yt_rec/app.py").touch()
    nonce = "1" * 32
    path = tmp_path / f"handoff-{nonce}.json"
    updates._write(path, {"nonce": nonce, "commit": COMMIT, "pid": 10,
                          "created": 50, "previous_root": str(previous)})
    monkeypatch.setattr(updates, "update_directory", lambda: tmp_path)
    monkeypatch.setattr("yt_rec.instance.default_lock_path", lambda: tmp_path / "instance.lock")
    return path, root, previous


class Exited:
    def __init__(self, pid, created):
        assert (pid, created) == (10, 50)

    def exited(self):
        return True

    def close(self):
        pass


def test_manual_exit_before_arming_does_not_relaunch(handoff):
    path, _, _ = handoff
    launch = Mock()
    updates.run_handoff(path, process_type=Exited, launch=launch, sleep=lambda _: None)
    launch.assert_not_called()


@pytest.mark.parametrize("matching_root", [True, False])
def test_startup_ack_identifies_only_the_requested_candidate(handoff, monkeypatch, matching_root):
    path, root, previous = handoff
    monkeypatch.setenv("YT_REC_UPDATE_JOB", str(path))
    monkeypatch.setattr(updates, "source_root", lambda: root if matching_root else previous)
    if matching_root:
        updates.acknowledge_startup()
        assert updates._json(path.with_suffix(".ack")) == {
            "nonce": "1" * 32, "commit": COMMIT, "pid": updates.os.getpid(),
        }
    else:
        with pytest.raises(updates.UpdateError, match="다릅니다"):
            updates.acknowledge_startup()
        assert not path.with_suffix(".ack").exists()
    assert "YT_REC_UPDATE_JOB" not in updates.os.environ


def test_ready_ack_publishes_activation_only_for_exact_child(handoff):
    path, root, _ = handoff
    path.with_suffix(".go").touch()
    child = SimpleNamespace(pid=20, poll=lambda: None)

    def launch(actual, **kwargs):
        assert actual == root and kwargs == {"job": path}
        updates._write(path.with_suffix(".ack"), {"nonce": "1" * 32, "commit": COMMIT, "pid": child.pid})
        return child

    updates.run_handoff(path, process_type=Exited, launch=launch, sleep=lambda _: None)
    assert updates._json(path.parent / "active.json") == {"commit": COMMIT}
    assert updates._json(path.parent / "last-result.json")["ok"] is True


def test_definite_spawn_failure_rolls_back_once(handoff):
    path, root, previous = handoff
    path.with_suffix(".go").touch()
    calls = []

    def launch(actual, **kwargs):
        calls.append((actual, kwargs))
        if actual == root:
            raise OSError("blocked")
        return Mock()

    with pytest.raises(updates.UpdateError, match="이전 버전"):
        updates.run_handoff(path, process_type=Exited, launch=launch, sleep=lambda _: None)
    assert calls == [(root, {"job": path}), (previous, {"no_check": True})]
    assert not (path.parent / "active.json").exists()


@pytest.mark.parametrize("exit_code", [0, 1])
def test_exited_candidate_only_rolls_back_on_failure(handoff, exit_code):
    path, root, previous = handoff
    path.with_suffix(".go").touch()
    launch = Mock(return_value=SimpleNamespace(pid=20, poll=lambda: exit_code))
    with pytest.raises(updates.UpdateError):
        updates.run_handoff(path, process_type=Exited, launch=launch, sleep=lambda _: None)
    expected = [((root,), {"job": path})]
    if exit_code:
        expected.append(((previous,), {"no_check": True}))
    assert [(call.args, call.kwargs) for call in launch.call_args_list] == expected
    assert not (path.parent / "active.json").exists()


def test_living_unacknowledged_candidate_is_not_rolled_back(handoff):
    path, _, _ = handoff
    path.with_suffix(".go").touch()
    launch = Mock(return_value=SimpleNamespace(pid=20, poll=lambda: None))
    ticks = iter([0, 0, 61])
    with pytest.raises(updates.UpdateError, match="실행 중"):
        updates.run_handoff(path, process_type=Exited, launch=launch,
                            clock=lambda: next(ticks), sleep=lambda _: None)
    assert launch.call_count == 1
    assert not (path.parent / "active.json").exists()


def test_live_old_process_is_never_killed_or_replaced(handoff):
    path, _, _ = handoff
    path.with_suffix(".go").touch()

    class Alive(Exited):
        def exited(self):
            return False

    launch = Mock()
    ticks = iter([0, 121])
    with pytest.raises(updates.UpdateError, match="종료되지"):
        updates.run_handoff(path, process_type=Alive, launch=launch,
                            clock=lambda: next(ticks), sleep=lambda _: None)
    launch.assert_not_called()


def test_bad_child_ack_never_activates_or_launches_rollback(handoff):
    path, _, _ = handoff
    path.with_suffix(".go").touch()
    updates._write(path.with_suffix(".ack"), {"nonce": "wrong", "commit": COMMIT, "pid": 20})
    launch = Mock(return_value=SimpleNamespace(pid=20, poll=lambda: None))
    with pytest.raises(updates.UpdateError, match="일치"):
        updates.run_handoff(path, process_type=Exited, launch=launch, sleep=lambda _: None)
    assert launch.call_count == 1
    assert not (path.parent / "active.json").exists()


@pytest.fixture
def session(qapp, monkeypatch):
    desktop = QObject()
    desktop.stopped = False
    desktop.context = SimpleNamespace(window=Mock(exiting=False), state=SimpleNamespace(recordings={}),
                                      source=SimpleNamespace(try_begin_idle_shutdown=Mock(return_value=True),
                                                             cancel_idle_shutdown=Mock()))
    monkeypatch.setattr(updates, "current_commit", lambda _: OLD)
    result = UpdateSession(desktop)
    yield result
    result.stop()


def test_gui_active_recording_defers_even_helper_preparation(session, monkeypatch):
    session._commit = COMMIT
    session.desktop.context.state.recordings = {"video": object()}
    prepare = Mock()
    monkeypatch.setattr(updates, "prepare_handoff", prepare)
    session._restart_when_idle()
    prepare.assert_not_called()
    session.desktop.context.source.try_begin_idle_shutdown.assert_not_called()


def test_helper_ready_before_atomic_claim_and_exit(session, tmp_path, monkeypatch):
    session._commit = COMMIT
    path = tmp_path / ("handoff-" + "1" * 32 + ".json")
    helper = SimpleNamespace(poll=lambda: None)
    monkeypatch.setattr(updates, "prepare_handoff", lambda *_: (path, helper))
    session._restart_when_idle()
    session.desktop.context.source.try_begin_idle_shutdown.assert_not_called()
    updates._write(path.with_suffix(".ready"), {"nonce": "1" * 32})
    session._restart_when_idle()
    assert path.with_suffix(".go").exists()
    session.desktop.context.source.try_begin_idle_shutdown.assert_called_once()
    session.desktop.context.window.request_exit.assert_called_once()


def test_busy_recorder_after_gui_clear_keeps_recording(session, tmp_path, monkeypatch):
    session._commit = COMMIT
    path = tmp_path / ("handoff-" + "1" * 32 + ".json")
    monkeypatch.setattr(updates, "prepare_handoff", lambda *_: (path, SimpleNamespace(poll=lambda: None)))
    session._restart_when_idle()
    updates._write(path.with_suffix(".ready"), {"nonce": "1" * 32})
    session.desktop.context.source.try_begin_idle_shutdown.return_value = False
    session._restart_when_idle()
    assert not path.with_suffix(".go").exists()
    session.desktop.context.window.request_exit.assert_not_called()


def test_manual_exit_cancels_late_install_completion(session):
    session.stop()
    session._on_finished(COMMIT, "")
    assert session._commit is None
    assert not session._idle.isActive()


def test_helper_failure_keeps_manual_retry_available(session, monkeypatch):
    session._commit = COMMIT
    monkeypatch.setattr(updates, "prepare_handoff", Mock(side_effect=OSError("temporary")))
    session._restart_when_idle()
    assert not session._closed and session._commit is None
    session.desktop.context.window.request_exit.assert_not_called()
    install = Mock(return_value=None)
    monkeypatch.setattr(updates, "prepare_update", install)
    session.check()
    session._worker.join(2)
    assert install.call_count == 1


def test_status_signal_updates_real_qt_statusbar(qapp, state, window_settings, monkeypatch):
    from yt_rec.app import AppContext, DesktopSession
    from yt_rec.ui.main_window import MainWindow
    monkeypatch.setattr(updates, "current_commit", lambda _: OLD)
    window = MainWindow(state, settings=window_settings)
    desktop = DesktopSession(AppContext(qapp, state, window))
    updater = UpdateSession(desktop)
    try:
        updater.changed.emit("새 버전 설치 중")
        assert window.statusBar().currentMessage() == "새 버전 설치 중"
    finally:
        updater.stop()
        window.desktop_managed = False
        window.close()


def test_candidate_install_runs_off_gui_thread(session, qapp, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def prepare(*args):
        entered.set()
        assert release.wait(2)
        return None

    monkeypatch.setattr(updates, "prepare_update", prepare)
    session.check()
    assert entered.wait(2)
    assert session._worker.is_alive()
    qapp.processEvents()  # The GUI stays usable while installer waits.
    release.set()
    session._worker.join(2)
    qapp.processEvents()
    assert session._worker is None

