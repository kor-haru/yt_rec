"""Production wiring with fake I/O: proves no real receiver or download."""

from __future__ import annotations

import queue
import json
from dataclasses import replace
import threading
import time
from datetime import timedelta

import pytest
from PySide6.QtCore import QThread

from backend_fakes import FakeAuth, FakeYouTube
from yt_rec.backend import source as production
from yt_rec.backend.archive import ArchiveStore
from yt_rec.backend.notifications import LiveNotification
from yt_rec.backend.recorder import EngineRecorder
from yt_rec.backend.schedule import EARLY_CHECK_WINDOW_SECONDS, FileScheduleStore, ScheduledLive
from yt_rec.backend.selection import FileSeenStore, FileSelectionStore
from yt_rec.backend.tokens import MemoryTokenStore
from yt_rec.backend.youtube import ChannelRef, LiveBroadcast, VideoState
from yt_rec.logs import LogStore
from yt_rec.recording.engine import RecordingEngine
from yt_rec.recording.events import (
    ProgressReported, RecordingFinished, RecordingResult, RecordingStatus,
    StallDetected, StatusChanged,
)
from yt_rec.recording.metadata import LiveMetadata
from yt_rec.recording.options import RecordingOptions, save_settings
from yt_rec.recording.progress import ProgressSnapshot
from yt_rec.state import commands as cmd, events as ev
from yt_rec.state.models import CompletionStatus, ConnectionState, RecordingState, WatchState

VIDEO, OTHER, THIRD = "notify00001", "notify00002", "notify00003"


def until(qapp, predicate, *, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return
        time.sleep(0.005)
    assert predicate(), "expected backend event was not delivered"


def flush(source, qapp):
    done = threading.Event()
    source._run(done.set)
    until(qapp, done.is_set)
    # Worker completion guarantees emission, not delivery of queued Qt signals.
    qapp.processEvents()


@pytest.fixture
def production_backend(tmp_path, monkeypatch, qapp):
    """Use the actual factory/controller/recorder, replacing external I/O only."""
    engines = {}
    events = []
    selected = FileSelectionStore(tmp_path / "channels.json")
    selected.save(["UC1"])
    seen = FileSeenStore(tmp_path / "seen.json")
    options = RecordingOptions(output_dir=tmp_path / "recordings", max_recordings=1)
    options.output_dir.mkdir()
    settings = tmp_path / "settings.json"
    save_settings(options, settings)

    class Api(FakeYouTube):
        def __init__(self):
            super().__init__(subs=[ChannelRef("UC1", "selected"), ChannelRef("UC2", "other")])
            self.get_calls = []
            self.network_threads = []
            self.lives_by_id = {v: LiveBroadcast(v, "UC1", "test only") for v in (VIDEO, OTHER, THIRD)}
            self.block = None
            self.entered = threading.Event()
            self.release = threading.Event()

        def _network(self):
            self.network_threads.append(QThread.currentThread())

        def load_account_label(self):
            self._network()
            return super().load_account_label()

        def list_subscriptions(self):
            self._network()
            return super().list_subscriptions()

        def get_live(self, video_id):
            self._network()
            self.get_calls.append(video_id)
            if video_id == self.block:
                self.entered.set()
                assert self.release.wait(5)
            return self.lives_by_id.get(video_id)

        def get_video_state(self, video_id):
            live = self.get_live(video_id)
            return VideoState(video_id, "live", live) if live else VideoState(video_id, "none")

    class Engine:
        def __init__(self, options, on_event=None):
            self.options = options
            self.emit = on_event
            self.actions = queue.Queue()

        def clear_stop(self):
            pass

        def recover_pending(self):
            return []

        def request_stop(self):
            self.actions.put(("finish", False))

        def record(self, video_id, *, fresh=False, historical_paths=()):
            self.fresh = fresh
            self.historical_paths = historical_paths
            engines[video_id] = self
            while True:
                action, value = self.actions.get(timeout=10)
                if action == "progress":
                    self.emit(ProgressReported(video_id=video_id, snapshot=ProgressSnapshot(
                        status="downloading", downloaded_bytes=value, elapsed=1,
                    )))
                elif action == "stall":
                    self.emit(StallDetected(video_id=video_id, idle_seconds=30))
                elif action == "status":
                    self.emit(StatusChanged(video_id=video_id, status=value))
                else:
                    result = RecordingResult(
                        video_id=video_id, status=RecordingStatus.COMPLETED if value else RecordingStatus.FAILED,
                        metadata=LiveMetadata.placeholder_for(video_id), work_dir=self.options.output_dir,
                        finished_at=time.time(),
                    )
                    self.emit(RecordingFinished(video_id=video_id, result=result))
                    return result

    api = Api()
    monkeypatch.setattr(production, "load_settings", lambda: options)
    monkeypatch.setattr(production, "save_settings", lambda value: save_settings(value, settings))
    monkeypatch.setattr(production, "default_settings_path", lambda: settings)
    monkeypatch.setattr(production, "FileSeenStore", lambda: seen)
    monkeypatch.setattr(production, "FileSelectionStore", lambda: selected)
    monkeypatch.setattr(production, "default_token_store", lambda: MemoryTokenStore("saved-test-credentials"))
    monkeypatch.setattr(production, "GoogleAuth", FakeAuth)
    monkeypatch.setattr(production, "session_from_credentials", lambda _: object())
    monkeypatch.setattr(production, "YouTubeApi", lambda _: api)
    monkeypatch.setattr(production, "EngineRecorder", lambda *args, **kwargs: EngineRecorder(*args, engine_cls=Engine, **kwargs))
    monkeypatch.setattr(production, "ArchiveStore", lambda: ArchiveStore(tmp_path / "archive.json"))
    monkeypatch.setattr(production, "LogStore", lambda **kwargs: LogStore(tmp_path / "logs", **kwargs))
    sources = []

    def factory(**kwargs):
        source = production.create_backend_source(**kwargs)
        source.event_ready.connect(events.append)
        sources.append(source)
        return source, api, engines, selected, seen, events

    try:
        yield factory
    finally:
        api.release.set()
        for source in sources:
            source.begin_shutdown()
            source.stop()
        qapp.processEvents()


@pytest.fixture
def wired(production_backend, qapp):
    result = production_backend()
    source, _, _, _, _, events = result
    source.start()
    until(qapp, lambda: any(isinstance(e, ev.ConnectionChanged) and e.state is ConnectionState.CONNECTED for e in events))
    flush(source, qapp)
    return result


def notice(video_id=VIDEO):
    # Explicit test double for a future authenticated adapter, not delivery proof.
    return LiveNotification(video_id, time.time(), synthetic=False)


def diagnostic(events, status):
    return [e.entry for e in events if isinstance(e, ev.LogAppended)
            and e.entry.source == "notification" and f": {status};" in e.entry.message]


@pytest.mark.parametrize("status", [RecordingStatus.COMPLETED, RecordingStatus.PARTIAL])
def test_startup_recovery_refreshes_blocked_archive_once(production_backend, qapp, monkeypatch, tmp_path, status):
    source, api, _, _, _, events = production_backend()
    root = tmp_path / "recordings"
    work = root / ".yt-rec" / VIDEO
    failed = RecordingResult(
        video_id=VIDEO, status=RecordingStatus.FAILED,
        metadata=LiveMetadata.placeholder_for(VIDEO), work_dir=work,
        finished_at=1.0, message="병합 검증 실패: ffprobe 실패: [WinError 4551]",
    )
    RecordingEngine._save_state(work, failed)
    path = root / "recovered.mp4"

    def recover_pending(self):
        assert threading.current_thread() is not threading.main_thread()
        path.write_bytes(b"recovered media")
        recovered = replace(failed, status=status, output_path=path, finished_at=time.time(), message="")
        RecordingEngine._save_state(work, recovered)
        return [recovered]

    monkeypatch.setattr(source._controller._recorder._engine_cls, "recover_pending", recover_pending)
    source.start()
    until(qapp, lambda: any(isinstance(e, ev.CompletedChanged) and e.completed
                            and e.completed[0].output_path == str(path) for e in events))
    flush(source, qapp)
    snapshots = [e.completed for e in events if isinstance(e, ev.CompletedChanged)]
    assert snapshots[0][0].status is CompletionStatus.FAILED
    assert "WinError 4551" in snapshots[0][0].note
    final, = snapshots[-1]
    finished, = [e.completed for e in events if isinstance(e, ev.RecordingFinished)]
    assert final.status is finished.status is CompletionStatus(status.value)
    assert not api.get_calls


def test_update_idle_waits_for_inflight_metadata_and_queued_commands(wired, qapp):
    source, api, engines, _, _, _ = wired
    api.block = VIDEO
    source.record_pasted(VIDEO)
    assert api.entered.wait(2)
    assert not engines  # Metadata is in flight but no engine has registered yet.
    accepted = threading.Event()
    source._run(accepted.set)
    assert not source.try_begin_idle_shutdown()
    assert not source._controller._recorder._closing
    api.release.set()
    until(qapp, accepted.is_set)
    until(qapp, lambda: VIDEO in engines)
    assert not source.try_begin_idle_shutdown()


def test_update_idle_waits_for_schedule_dispatch_and_blocks_new_work(wired, qapp):
    source, _, _, _, _, _ = wired
    flush(source, qapp)
    until(qapp, lambda: source._queue.unfinished_tasks == 0)
    entered, release = threading.Event(), threading.Event()

    def dispatch():
        with source._notifications._dispatch_lock:
            entered.set()
            assert release.wait(3)

    worker = threading.Thread(target=dispatch)
    worker.start()
    try:
        assert entered.wait(2)
        assert not source.try_begin_idle_shutdown()
    finally:
        release.set()
        worker.join(3)
    assert source.try_begin_idle_shutdown()
    called = threading.Event()
    source._run(called.set)
    assert not called.is_set() and source._queue.unfinished_tasks == 0
    assert not source._controller._recorder.start(OTHER)
    source.cancel_idle_shutdown()
    source._run(called.set)
    until(qapp, called.is_set)


def previous_recording(source, root=None, *, present=True):
    root = root or source._controller._options.output_dir
    work = root / ".yt-rec" / VIDEO
    work.mkdir(parents=True)
    output = root / "previous.mp4"
    if present:
        output.write_bytes(b"previous recording")
    state = work / "state.json"
    state.write_text(json.dumps({
        "video_id": VIDEO, "status": "completed", "output_path": str(output),
        "started_at": 1, "finished_at": 2, "metadata": {"title": "old", "channel": "old"},
    }), encoding="utf-8")
    return output, state


def test_paste_missing_file_with_retained_history_still_asks_and_cancel_preserves_history(wired, qapp):
    source, _, engines, _, seen, _ = wired
    output, state = previous_recording(source, present=False)
    before = state.read_bytes()
    seen.mark_done(VIDEO)
    questions, messages = [], []
    source.paste_confirmation_requested.connect(lambda *args: questions.append(args))
    source.paste_result.connect(messages.append)
    source.record_pasted(VIDEO)
    until(qapp, lambda: bool(questions))
    assert not engines
    source.confirm_pasted(VIDEO, questions[0][1], False)
    flush(source, qapp)
    assert not engines and messages
    assert not output.exists() and state.read_bytes() == before


@pytest.mark.parametrize("answer", [False, True])
@pytest.mark.parametrize("present", [False, True])
@pytest.mark.parametrize("status", ["live", "none", "ended"])
def test_paste_saved_history_requires_confirmation_and_preserves_existing_data(wired, qapp, answer, present, status):
    source, api, engines, _, _, _ = wired
    api.get_video_state = lambda video_id: VideoState(video_id, status, LiveBroadcast(video_id, "UC1", "saved video"))
    output, state = previous_recording(source, present=present)
    before = {path: path.read_bytes() for path in (output, state) if path.exists()}
    questions, messages = [], []
    source.paste_confirmation_requested.connect(lambda *args: questions.append(args))
    source.paste_result.connect(messages.append)
    source.record_pasted(VIDEO)
    until(qapp, lambda: bool(questions))
    video_id, token, paths = questions[0]
    assert paths == (str(output),) and engines == {}
    source.confirm_pasted(video_id, "stale-token", True)
    flush(source, qapp)
    assert engines == {}
    source.confirm_pasted(video_id, token, answer)
    if answer:
        until(qapp, lambda: VIDEO in engines)
        flush(source, qapp)
        assert engines[VIDEO].fresh is True
        assert engines[VIDEO].historical_paths == (str(output),)
        assert "영상 저장을 시작했습니다." in messages
    else:
        flush(source, qapp)
        assert engines == {}
    assert all(path.read_bytes() == data for path, data in before.items())


def test_paste_repeated_queued_request_reports_waiting_without_another_question(wired, qapp):
    source, _, engines, _, _, _ = wired
    source.record_pasted(OTHER)
    until(qapp, lambda: OTHER in engines)
    previous_recording(source)
    questions, messages = [], []
    source.paste_confirmation_requested.connect(lambda *args: questions.append(args))
    source.paste_result.connect(messages.append)
    source.record_pasted(VIDEO)
    until(qapp, lambda: bool(questions))
    source.confirm_pasted(VIDEO, questions[0][1], True)
    flush(source, qapp)
    assert VIDEO not in engines
    source.record_pasted(VIDEO)
    flush(source, qapp)
    assert len(questions) == 1 and messages[-1] == "이미 대기 중입니다"
    engines[OTHER].actions.put(("finish", True))
    until(qapp, lambda: VIDEO in engines)
    assert engines[VIDEO].fresh is True
    source.record_pasted(VIDEO)
    flush(source, qapp)
    assert "이미 저장 중" in messages[-1] and len(questions) == 1


@pytest.mark.parametrize("old_root", [False, True])
def test_paste_does_not_resurrect_dismissed_history(wired, qapp, tmp_path, old_root):
    source, _, engines, _, _, _ = wired
    root = tmp_path / "previous-output-root" if old_root else source._controller._options.output_dir
    output, _ = previous_recording(source, root)
    store = source._archive_store
    store.remember(root)
    store.dismiss(store.load())
    assert not store.load()
    questions = []
    source.paste_confirmation_requested.connect(lambda *args: questions.append(args))
    source.record_pasted(VIDEO)
    until(qapp, lambda: VIDEO in engines)
    assert questions == [] and engines[VIDEO].fresh is True
    assert output.read_bytes() == b"previous recording"


def test_paste_seen_only_and_untracked_output_does_not_ask(wired, qapp):
    source, _, engines, _, seen, _ = wired
    seen.mark_done(VIDEO)
    output = source._controller._options.output_dir / "untracked-existing.mp4"
    output.write_bytes(b"existing but no recording history")
    questions = []
    source.paste_confirmation_requested.connect(lambda *args: questions.append(args))
    source.record_pasted(VIDEO)
    until(qapp, lambda: VIDEO in engines)
    assert questions == [] and engines[VIDEO].fresh is True
    assert output.read_bytes() == b"existing but no recording history"


def test_paste_confirmation_cannot_start_after_output_settings_change(wired, qapp, tmp_path):
    source, _, engines, _, _, _ = wired
    previous_recording(source)
    questions, messages = [], []
    source.paste_confirmation_requested.connect(lambda *args: questions.append(args))
    source.paste_result.connect(messages.append)
    source.record_pasted(VIDEO)
    until(qapp, lambda: bool(questions))
    source._controller._options = replace(source._controller._options, output_dir=tmp_path / "changed")
    source.confirm_pasted(VIDEO, questions[0][1], True)
    until(qapp, lambda: bool(messages))
    assert "설정이 변경" in messages[-1] and not engines


def test_paste_passes_missing_old_work_root_output_identity_to_new_run(wired, qapp, tmp_path):
    source, _, engines, _, _, _ = wired
    output, state = previous_recording(source, present=False)
    old_work_root = tmp_path / "old-work-root"
    old_work_root.mkdir()
    state.parent.rename(old_work_root / VIDEO)
    source._archive_store.remember(output.parent, work_root=old_work_root)
    questions = []
    source.paste_confirmation_requested.connect(lambda *args: questions.append(args))
    source.record_pasted(VIDEO)
    until(qapp, lambda: bool(questions))
    source.confirm_pasted(VIDEO, questions[0][1], True)
    until(qapp, lambda: VIDEO in engines)
    assert engines[VIDEO].historical_paths == (str(output),)


def test_dismissed_missing_old_root_does_not_ask_but_protects_its_output_path(wired, qapp, tmp_path):
    source, _, engines, _, _, _ = wired
    output, state = previous_recording(source, present=False)
    old_work_root = tmp_path / "old-work-root"
    old_work_root.mkdir()
    state.parent.rename(old_work_root / VIDEO)
    source._archive_store.remember(output.parent, work_root=old_work_root)
    source._archive_store.dismiss(source._archive_store.load())
    assert source._archive_items() == ()
    questions = []
    source.paste_confirmation_requested.connect(lambda *args: questions.append(args))
    source.record_pasted(VIDEO)
    until(qapp, lambda: VIDEO in engines)
    assert not questions
    assert engines[VIDEO].historical_paths == (str(output),)


def test_factory_event_only_never_discovers_on_start_connect_selection_settings_or_ticks(wired, qapp):
    source, api, engines, selected, _, events = wired
    assert source._poll_timer is None
    assert isinstance(source._controller._recorder, EngineRecorder)
    source.handle_command(cmd.DisconnectAccount())
    source.handle_command(cmd.ConnectAccount(session_only=True))
    source.handle_command(cmd.SetWatchedChannels(("UC1", "UC2")))
    source.handle_command(cmd.RefreshSubscriptions())
    source.handle_command(cmd.UpdateSettings({"max_recordings": 2, "poll_interval_seconds": 300}))
    for _ in range(5):
        source.tick()
        source._run(source._controller.tick)
    flush(source, qapp)
    assert selected.load() == ("UC1", "UC2")
    assert source._controller._recorder.options.max_recordings == 2
    assert api.find_calls == api.get_calls == []
    assert not engines
    watch = [e for e in events if isinstance(e, ev.WatchStatusChanged)][-1]
    assert watch.state is WatchState.UNKNOWN and watch.next_check_at is None
    assert all(e.next_check_at is None for e in events if isinstance(e, ev.WatchStatusChanged))
    assert all(thread is not qapp.thread() for thread in api.network_threads)


def test_production_rejects_probe_synthetic_and_untrusted_inputs(wired, qapp):
    source, api, engines, _, _, events = wired
    assert not source.receive_notification(LiveNotification(VIDEO, time.time()), trusted=True)
    assert not source.receive_notification(notice())
    assert not source.receive_notification({"video_id": VIDEO, "synthetic": False}, trusted=True)
    flush(source, qapp)
    assert api.get_calls == [] and not engines
    assert len([e for e in events if isinstance(e, ev.LogAppended) and "알림 거절" in e.entry.message]) == 3
    with pytest.raises(ValueError, match="백그라운드"):
        production.create_backend_source(event_only=True, background=False)


def test_schedules_reach_the_screen_on_start_and_when_they_change(production_backend, qapp, tmp_path):
    """#108: 되살린 예약은 시작할 때 한 번, 새 예약은 등록될 때 화면으로 간다."""
    later = time.time() + 2 * 60 * 60
    FileScheduleStore(tmp_path / "upcoming_lives.json").save(
        [ScheduledLive(OTHER, later, time.time(), channel_id="UC1", title="저장된 예약")]
    )
    source, api, engines, _, _, events = production_backend()
    source.start()
    until(qapp, lambda: any(isinstance(e, ev.ConnectionChanged) and e.state is ConnectionState.CONNECTED for e in events))
    flush(source, qapp)
    changes = [e for e in events if isinstance(e, ev.SchedulesChanged)]
    assert len(changes) == 1
    restored, = changes[0].schedules
    assert (restored.video_id, restored.channel_id, restored.title) == (OTHER, "UC1", "저장된 예약")
    assert restored.scheduled_at.timestamp() == pytest.approx(later)
    assert restored.scheduled_at - restored.checks_from == timedelta(seconds=EARLY_CHECK_WINDOW_SECONDS)

    api.get_video_state = lambda video_id: VideoState(
        video_id, "upcoming", LiveBroadcast(video_id, "UC1", "새 예약"), later,
    )
    assert source.receive_notification(notice(), trusted=True)
    flush(source, qapp)
    changes = [e for e in events if isinstance(e, ev.SchedulesChanged)]
    assert len(changes) == 2
    assert [item.video_id for item in changes[-1].schedules] == [VIDEO, OTHER]  # 예정 시각, ID 순
    assert not engines


def test_flush_delivers_logs_queued_after_the_first_gui_event_pass(wired, qapp, monkeypatch):
    source, api, engines, _, _, events = wired
    entered, release, drained = (threading.Event() for _ in range(3))

    def block_worker():
        entered.set()
        assert release.wait(5)

    run, process_events = source._run, qapp.processEvents
    source._run(block_worker)
    try:
        assert entered.wait(5)
        assert not source.receive_notification(LiveNotification(VIDEO, time.time()), trusted=True)
        assert not source.receive_notification(notice())
        assert not source.receive_notification({"video_id": VIDEO, "synthetic": False}, trusted=True)

        def mark_drained(work):
            def finish():
                work()
                drained.set()
            run(finish)

        def worker_finishes_after_event_pass():
            process_events()
            release.set()
            assert drained.wait(5)

        # Force the worker to finish between processEvents() and done.is_set().
        # Its three Qt log signals remain queued even though the FIFO is empty.
        with monkeypatch.context() as patch:
            patch.setattr(source, "_run", mark_drained)
            patch.setattr(qapp, "processEvents", worker_finishes_after_event_pass)
            flush(source, qapp)
        assert api.get_calls == [] and not engines
        assert len([e for e in events if isinstance(e, ev.LogAppended) and "알림 거절" in e.entry.message]) == 3
    finally:
        release.set()


def test_trusted_notice_handoff_actual_progress_completion_and_dedup(wired, qapp):
    source, api, engines, _, seen, events = wired
    assert source.receive_notification(notice(), trusted=True)
    until(qapp, lambda: VIDEO in engines and bool(diagnostic(events, "handed")))
    source.receive_notification(notice(), trusted=True)
    flush(source, qapp)
    assert api.get_calls == [VIDEO] and api.find_calls == []
    assert diagnostic(events, "received") and len(diagnostic(events, "handed")) == 1
    assert "첫 미디어=None" in diagnostic(events, "handed")[0].message
    # UI status/progress events are not engine byte evidence.
    source.publish(ev.RecordingProgress(VIDEO, 100, timedelta(seconds=1), state=RecordingState.STALLED))
    engines[VIDEO].actions.put(("progress", 0))
    engines[VIDEO].actions.put(("status", RecordingStatus.FETCHING_METADATA))
    engines[VIDEO].actions.put(("stall", None))
    flush(source, qapp)
    assert not diagnostic(events, "receiving")
    engines[VIDEO].actions.put(("progress", 100))
    engines[VIDEO].actions.put(("finish", True))
    until(qapp, lambda: bool(diagnostic(events, "completed")))
    assert len(diagnostic(events, "receiving")) == 1
    assert "첫 미디어=None" not in diagnostic(events, "receiving")[0].message
    assert all("coverage=unknown" in entry.message for status in ("handed", "receiving", "completed") for entry in diagnostic(events, status))
    assert FileSeenStore(seen.path).is_done(VIDEO)
    source.receive_notification(notice(), trusted=True)
    flush(source, qapp)
    assert api.get_calls == [VIDEO]
    assert all(thread is not qapp.thread() for thread in api.network_threads)


def test_only_an_actual_handoff_asks_the_receiver_to_watch(wired, qapp):
    """수신 브라우저의 짧은 시청은 녹화로 넘어간 영상에만 걸린다 (#118).

    무시된 알림·중복 알림·진행·완료는 부르지 않는다. 녹화는 이 신호의 결과를 모른다.
    """
    source, api, engines, _, _, events = wired
    handed: list[str] = []
    source.recording_handed.connect(handed.append)
    api.lives_by_id[OTHER] = LiveBroadcast(OTHER, "UC2", "not selected")
    source.receive_notification(notice(OTHER), trusted=True)
    assert source.receive_notification(notice(), trusted=True)
    until(qapp, lambda: VIDEO in engines and bool(diagnostic(events, "handed")))
    source.receive_notification(notice(), trusted=True)
    engines[VIDEO].actions.put(("progress", 100))
    engines[VIDEO].actions.put(("finish", True))
    until(qapp, lambda: bool(diagnostic(events, "completed")))
    flush(source, qapp)
    assert handed == [VIDEO]


def test_slot_release_and_capacity_changes_resume_only_pending_notices(wired, qapp):
    source, api, engines, _, _, events = wired
    source.receive_notification(notice(), trusted=True)
    until(qapp, lambda: VIDEO in engines)
    source.receive_notification(notice(OTHER), trusted=True)
    source.receive_notification(notice(OTHER), trusted=True)
    until(qapp, lambda: source._notifications.pending_video_ids == (OTHER,))
    assert api.get_calls == [VIDEO, OTHER]
    source.handle_command(cmd.UpdateSettings({"max_recordings": 2}))
    until(qapp, lambda: OTHER in engines)
    source.receive_notification(notice(THIRD), trusted=True)
    until(qapp, lambda: source._notifications.pending_video_ids == (THIRD,))
    engines[VIDEO].actions.put(("finish", False))
    # 실패 결과는 엔진 스레드에서 Qt 큐로 온다. THIRD 가 먼저 보여도 함께 기다린다.
    until(qapp, lambda: THIRD in engines and bool(diagnostic(events, "failed")))
    assert api.get_calls == [VIDEO, OTHER, OTHER, THIRD, THIRD]
    assert not source._notifications.pending_video_ids
    assert api.find_calls == []


def test_reconnect_and_selection_revalidate_pending_without_discovery(wired, qapp):
    source, api, engines, _, _, events = wired
    source.handle_command(cmd.DisconnectAccount())
    flush(source, qapp)
    source.receive_notification(notice(), trusted=True)
    until(qapp, lambda: source._notifications.pending_video_ids == (VIDEO,))
    assert api.get_calls == []
    source.handle_command(cmd.ConnectAccount(session_only=True))
    until(qapp, lambda: VIDEO in engines)
    source.receive_notification(notice(OTHER), trusted=True)
    until(qapp, lambda: source._notifications.pending_video_ids == (OTHER,))
    source.handle_command(cmd.SetWatchedChannels(("UC2",)))
    # 대기열에서 빠지는 것은 API 확인 전이다. 무시 결과가 Qt 큐를 거쳐 도착할 때까지 기다린다.
    until(qapp, lambda: not source._notifications.pending_video_ids and bool(diagnostic(events, "ignored")))
    assert OTHER not in engines
    source.receive_notification(notice(THIRD), trusted=True)
    flush(source, qapp)
    assert THIRD not in engines
    assert api.find_calls == []


def test_shutdown_during_video_check_prevents_start_and_new_input(wired, qapp):
    source, api, engines, _, seen, _ = wired
    api.block = VIDEO
    source.receive_notification(notice(), trusted=True)
    until(qapp, api.entered.is_set)
    source.begin_shutdown()
    api.release.set()
    source.stop()
    assert not engines and not seen._started
    assert not source.receive_notification(notice(OTHER), trusted=True)
    assert api.get_calls == [VIDEO] and api.find_calls == []


def test_shutdown_keeps_completion_seen_without_draining_pending(wired, qapp, monkeypatch):
    source, api, engines, _, seen, _ = wired
    source.receive_notification(notice(), trusted=True)
    until(qapp, lambda: VIDEO in engines)
    source.receive_notification(notice(OTHER), trusted=True)
    until(qapp, lambda: source._notifications.pending_video_ids == (OTHER,))
    # Simulate a completed engine releasing its slot during shutdown.
    monkeypatch.setattr(engines[VIDEO], "request_stop", lambda: engines[VIDEO].actions.put(("finish", True)))
    source.begin_shutdown()
    source.stop()
    assert FileSeenStore(seen.path).is_done(VIDEO)
    assert OTHER not in engines
    assert api.get_calls == [VIDEO, OTHER]
    assert not source._worker.is_alive()


def test_shutdown_between_notice_guard_and_recorder_start_rejects_handoff(wired, qapp, monkeypatch):
    source, api, engines, _, seen, _ = wired
    recorder = source._controller._recorder
    entered, release = threading.Event(), threading.Event()
    original = recorder.start
    def delayed_start(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)
    monkeypatch.setattr(recorder, "start", delayed_start)
    try:
        source.receive_notification(notice(), trusted=True)
        until(qapp, entered.is_set)
        source.begin_shutdown()
        release.set()
        source.stop()
        assert not engines and not seen._started
        assert not source._notifications.pending_video_ids
        assert recorder.start(OTHER) is False
        assert api.get_calls == [VIDEO]
    finally:
        release.set()


def test_recorder_join_waits_for_post_slot_release_finalization(tmp_path):
    entered, release, joined = threading.Event(), threading.Event(), threading.Event()
    class Engine:
        def __init__(self, *args, **kwargs):
            pass
        def clear_stop(self):
            pass
        def record(self, video_id):
            return type("Result", (), {"succeeded": True})()
    def finalize(_video, _ok):
        entered.set()
        assert release.wait(5)
    recorder = EngineRecorder(RecordingOptions(output_dir=tmp_path), lambda _: None,
                              engine_cls=Engine, on_result=finalize)
    waiter = threading.Thread(target=lambda: (recorder.join_all(timeout=None), joined.set()))
    try:
        recorder.start(VIDEO)
        assert entered.wait(5)
        assert not recorder.is_recording(VIDEO)  # Capacity is available already.
        waiter.start()
        assert not joined.wait(0.05)
        release.set()
        waiter.join(5)
        assert joined.is_set()
    finally:
        release.set()
        recorder.join_all(timeout=5)


def test_slow_notification_lookup_does_not_block_active_engine_progress_or_completion(wired, qapp):
    source, api, engines, _, seen, events = wired
    source.receive_notification(notice(), trusted=True)
    until(qapp, lambda: VIDEO in engines)
    api.block = OTHER
    source.receive_notification(notice(OTHER), trusted=True)
    until(qapp, api.entered.is_set)
    try:
        engines[VIDEO].actions.put(("progress", 100))
        engines[VIDEO].actions.put(("finish", True))
        until(qapp, lambda: bool(diagnostic(events, "completed")), timeout=0.5)
        assert diagnostic(events, "receiving")
        assert FileSeenStore(seen.path).is_done(VIDEO)
        assert not api.release.is_set()
    finally:
        api.release.set()
    until(qapp, lambda: OTHER in engines)
    assert api.get_calls == [VIDEO, OTHER]
