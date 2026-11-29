"""AppState 에 붙는 실제 이벤트 소스."""

from __future__ import annotations

import queue
import threading
import time
from uuid import uuid4
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from PySide6.QtCore import QThread, QTimer, Signal, Slot

from yt_rec.recording.options import RecordingOptions, default_settings_path, load_settings, save_settings
from yt_rec.recording.events import ProgressReported
from yt_rec.logs import LogStore, sanitize_event
from yt_rec.state import commands as cmd
from yt_rec.state import events as ev
from yt_rec.state.models import CompletedRecording, CompletionStatus, ConnectionState, LogEntry, NotificationHistoryEntry, Severity, UpcomingLive
from yt_rec.state.store import EventSource, MAX_COMPLETED

from .archive import ArchiveStore, archive_key, load_archive, open_archive_path
from .controller import WATCH_INTERVAL_SECONDS, WatchController
from .notifications import LiveNotification, NotificationRecorder, NotificationResult
from .notification_history import MAX_HISTORY, NotificationHistoryStore, ReceivedNotification
from .oauth import GoogleAuth
from .recorder import EngineRecorder
from .schedule import EARLY_CHECK_WINDOW_SECONDS, FileScheduleStore, ScheduledLive, ScheduleStore, ScheduleWaker
from .selection import FileSeenStore, FileSelectionStore
from .tokens import default_token_store
from .youtube import YouTubeApi, session_from_credentials

__all__ = ["BackendSource", "create_backend_source"]

_SENTINEL = object()


def _upcoming(entry: ScheduledLive) -> UpcomingLive:
    """화면에 보낼 예약 한 건. 확인 횟수는 빼고 창이 열리는 시각을 함께 준다."""
    at = datetime.fromtimestamp(entry.scheduled_at, timezone.utc)
    return UpcomingLive(
        entry.video_id, entry.channel_id, entry.title, at,
        checks_from=at - timedelta(seconds=EARLY_CHECK_WINDOW_SECONDS),
    )


class BackendSource(EventSource):
    """컨트롤러를 감싼 EventSource.

    ``background=True`` 이면 명령을 단일 FIFO 워커에서 직렬화한다. OAuth
    루프백 대기와 API 호출이 GUI 를 막지 않게 하기 위해서다. 결과는
    :attr:`event_ready` 로만 나간다.
    """

    #: 실제 수신 알림이 녹화로 넘어갔다(``handed``). 영상 ID 만 싣는다 (#118).
    #: 작업 스레드에서 방출하므로 받는 쪽은 큐 연결로 GUI 스레드에서 처리한다.
    recording_handed = Signal(str)
    paste_confirmation_requested = Signal(str, str, object)
    paste_result = Signal(str)

    def __init__(
        self,
        controller: WatchController,
        *,
        background: bool = False,
        poll_interval_ms: int = WATCH_INTERVAL_SECONDS * 1000,
        log_store: LogStore | None = None,
        archive_store: ArchiveStore | None = None,
        notification_history_store: NotificationHistoryStore | None = None,
        schedule_store: ScheduleStore | None = None,
    ) -> None:
        super().__init__()
        if controller.event_only and not background:
            raise ValueError("이벤트 전용 소스는 백그라운드 작업 스레드가 필요합니다")
        self._controller = controller
        self._background = background
        self._poll_interval_ms = poll_interval_ms
        self._poll_timer: QTimer | None = None
        self._queue: queue.Queue[object] = queue.Queue()
        self._worker: threading.Thread | None = None
        self._poll_pending = False
        self._poll_flag = threading.Lock()
        self._stopping = False
        self._idle_claimed = False
        self._enqueue_lock = threading.Lock()
        self.log_store = log_store
        self._archive_store = archive_store
        self._history_store = notification_history_store
        self._history: tuple[NotificationHistoryEntry, ...] = ()
        self._history_error = ""
        self._history_loaded = False
        self._unsaved_results: dict[str, CompletedRecording] = {}
        self._results_lock = threading.Lock()
        self._paste_confirmations: dict[str, tuple[str, RecordingOptions]] = {}
        self._manual_requests: set[str] = set()
        self._notification_capacity = controller._options.max_recordings
        self._notifications = NotificationRecorder(
            youtube=lambda: controller._youtube if controller._connected and (
                controller._browser is None or controller._browser.available
            ) else None,
            selection=controller._selection, recorder=controller._recorder,
            seen=controller._seen, on_update=self._notification_update,
            can_start=lambda: not self._stopping and not self._idle_claimed,
            schedules=schedule_store,
            record_premieres=lambda: controller._options.record_premieres,
            on_schedule=self._schedules_changed,
        ) if controller.event_only else None
        # 예약 라이브 전용 대기자. 예약이 없으면 자고, 예정 시각에만 깨어난다.
        self._schedule_waker = ScheduleWaker(
            due_at=self._notifications.next_schedule_at,
            on_due=self._notifications.check_schedules,
        ) if self._notifications is not None else None

    def browser_changed(self, ready: bool) -> None:
        browser = self._controller._browser
        if browser is None or self._stopping:
            return
        browser.invalidate()
        generation = browser.generation
        def update() -> None:
            if browser.generation != generation:
                return
            if ready:
                self._controller.refresh_browser()
            else:
                self._controller.browser_unavailable()
        self._run(update)

    def _schedules_changed(self) -> None:
        """예약이 바뀌었다. 대기자를 다시 계산시키고 화면에 목록 전체를 보낸다."""
        if self._schedule_waker is not None:
            self._schedule_waker.wake()
        self._publish_schedules()

    def _publish_schedules(self) -> None:
        if self._notifications is not None:
            self.publish(ev.SchedulesChanged(tuple(_upcoming(item) for item in self._notifications.schedules)))

    @Slot(object)
    def handle_command(self, command: object) -> None:
        def handle() -> None:
            if isinstance(command, cmd.RefreshArchive):
                self._refresh_archive()
            elif isinstance(command, cmd.DeleteNotificationHistory):
                self._delete_notification_history(command.entry_id)
            elif isinstance(command, cmd.DismissArchive):
                self._dismiss_archive(command)
            elif isinstance(command, cmd.DeleteArchiveFile):
                self._delete_archive_file(command)
            elif isinstance(command, cmd.OpenRecordingPath):
                try:
                    open_archive_path(command.path, reveal=command.reveal)
                except (OSError, ValueError) as exc:
                    self._warning(f"파일을 열지 못했습니다: {exc}")
            else:
                self._controller.handle_command(command)  # type: ignore[arg-type]
                if self._notifications is not None and isinstance(command, cmd.SetWatchedChannels):
                    self._notifications.resume()
        self._run(handle)

    def record_notification_history(self, notice: ReceivedNotification, *, trusted: bool = False) -> bool:
        """Native-only metadata input. No API calls; saving cannot reject a video."""
        if (self._stopping or self._worker is None or self._notifications is None
                or trusted is not True or not isinstance(notice, ReceivedNotification)
                or notice.synthetic is not False):
            return False
        # Keep accepted arrivals on normal shutdown even when other queued work is discarded.
        return self._enqueue(notice)

    def _publish_history(self) -> None:
        self.publish(ev.NotificationHistoryChanged(self._history, self._history_error))

    def _load_notification_history(self) -> None:
        if self._history_store is None or self._history_loaded:
            return
        self._history_loaded = True
        try:
            self._history = self._history_store.load()
        except (OSError, ValueError, TypeError, RecursionError):
            self._history_error = "기존 알림 이력을 읽지 못했습니다. 원본 파일을 보존하며 새 알림은 이번 실행에서만 표시합니다."
            self._warning(self._history_error)
        self._publish_history()

    def _save_notification_history(self) -> bool:
        try:
            if self._history_store is None:
                raise OSError("알림 이력 저장소 없음")
            self._history_store.save(self._history)
        except (OSError, ValueError, TypeError):
            self._history_error = "알림 이력을 저장하지 못했습니다. 기존 파일은 보존됩니다. 새 알림은 이번 실행에서만 표시될 수 있으며 녹화 처리는 계속됩니다."
            self._warning(self._history_error)
            return False
        self._history_error = ""
        return True

    def _record_notification_history(self, notice: ReceivedNotification) -> None:
        self._load_notification_history()
        entry = NotificationHistoryEntry(uuid4().hex, notice.received_at, notice.title, notice.body)
        self._history = tuple(sorted((entry, *self._history), key=lambda item: item.received_at, reverse=True))[:MAX_HISTORY]
        self._save_notification_history()
        self._publish_history()

    def _delete_notification_history(self, entry_id: str) -> None:
        previous = self._history
        self._history = tuple(item for item in previous if item.entry_id != entry_id)
        if self._history == previous:
            return
        if not self._save_notification_history():
            self._history = previous
        self._publish_history()

    def receive_notification(self, notice: LiveNotification, *, trusted: bool = False) -> bool:
        """Queue one verified adapter input; True means accepted, not recorded.

        ``trusted`` is an internal caller assertion, NOT authentication. The
        native receiver must authenticate its source before calling this API.
        Probe/synthetic input is rejected even with trusted=True. The app connects
        its native receiver only; this method accepts no raw payload or URL.
        """
        if self._stopping or self._worker is None:
            return False
        if (self._notifications is None or trusted is not True
                or not isinstance(notice, LiveNotification) or notice.synthetic is not False):
            self._run(lambda: self._warning("알림 거절: 이벤트 전용 모드의 검증된 실제 수신 입력만 허용합니다. 합성·프로브 입력은 녹화하지 않습니다."))
            return False
        def receive() -> None:
            self._notification_update(NotificationResult(notice, "received"))
            self._notifications.receive(notice)
        self._run(receive)
        return True

    def record_pasted(self, video_id: str) -> None:
        """직접 붙여넣은 주소의 라이브는 녹화하고 일반 영상은 다운로드한다."""
        if self._stopping or self._worker is None or self._notifications is None:
            return
        self._run(lambda: self._record_pasted(video_id))

    def _record_pasted(self, video_id: str, *, confirmed: bool = False) -> None:
        if self._stopping or self._notifications is None:
            return
        if self._controller._recorder.is_recording(video_id):
            self.paste_result.emit("이미 저장 중인 영상입니다.")
            return
        if video_id in self._paste_confirmations:
            return
        try:
            recordings = tuple(item for item in self._archive_items() if item.recording_id == video_id)
            history = tuple(item.output_path or item.title or video_id for item in recordings)
            if history and not confirmed and video_id not in self._manual_requests:
                token = uuid4().hex
                self._paste_confirmations[video_id] = (token, self._controller._options)
                self.paste_confirmation_requested.emit(video_id, token, history)
                return
            self._manual_requests.add(video_id)
            # Dismissal hides confirmation history, not ownership of an old path.
            historical = self._archive_store.load(include_dismissed=True) if self._archive_store is not None else ()
            options = self._controller._options
            historical = (*historical, *recordings, *load_archive(options.output_dir, work_root=options.work_root))
            result = self._notifications.receive_pasted(
                LiveNotification(video_id, time.time(), synthetic=False),
                historical_paths=tuple(sorted({item.output_path for item in historical
                                              if item.recording_id == video_id and item.output_path})),
            )
            # Active/pending requests can return without a new update event.
            if video_id in self._manual_requests:
                if result.reason:
                    self.paste_result.emit(result.reason)
                if result.status not in {"queued", "scheduled"}:
                    self._manual_requests.discard(video_id)
        except (OSError, ValueError) as exc:
            self._manual_requests.discard(video_id)
            self.paste_result.emit(f"영상 저장을 시작하지 못했습니다: {exc}")

    def confirm_pasted(self, video_id: str, token: str, accepted: bool) -> None:
        def confirm() -> None:
            pending = self._paste_confirmations.get(video_id)
            if pending is None or pending[0] != token:
                return
            self._paste_confirmations.pop(video_id, None)
            if self._stopping:
                return
            if not accepted:
                self.paste_result.emit("영상 저장을 취소했습니다. 기존 파일은 그대로 보존됩니다.")
                return
            if pending[1] != self._controller._options:
                self.paste_result.emit("설정이 변경됐습니다. 주소를 다시 붙여넣어 주세요.")
                return
            self._record_pasted(video_id, confirmed=True)
        self._run(confirm)

    def _notification_update(self, result: NotificationResult) -> None:
        video_id = result.notification.video_id
        if video_id in self._manual_requests:
            message = "영상 저장을 시작했습니다." if result.status == "handed" else result.reason
            if message:
                self.paste_result.emit(message)
            if result.status not in {"queued", "scheduled"}:
                self._manual_requests.discard(video_id)
        self.publish(ev.LogAppended(LogEntry(
            at=datetime.now(timezone.utc),
            severity=Severity.WARNING if result.status == "failed" else Severity.INFO,
            source="notification",
            message=(f"알림 {result.notification.video_id}: {result.status}; "
                     f"수신={result.notification.received_at}; 녹화 전달={result.handed_to_recorder_at}; "
                     f"첫 미디어={result.first_media_at}; {result.reason}; "
                     f"coverage={result.coverage}: {result.coverage_reason}"),
        )))
        if result.status == "handed" and not result.notification.synthetic:
            self.recording_handed.emit(result.notification.video_id)

    def recording_progress(self, event: ProgressReported) -> None:
        """Engine byte evidence only. This callback performs no network I/O."""
        if self._notifications is not None:
            self._notifications.report_progress(
                event.video_id, int(event.snapshot.downloaded_bytes or 0), at=event.at,
            )

    def recording_finished(self, video_id: str, succeeded: bool) -> None:
        """Post-slot-release bookkeeping survives shutdown; only the worker drains."""
        if self._notifications is not None:
            # Do not enqueue finalization: shutdown discards queued commands.
            # The handler lock also orders actual byte evidence before completion.
            self._notifications.recording_finished(video_id, succeeded, resume=False)
            self._run(self._notifications.resume)
        elif succeeded:
            self._controller._seen.mark_done(video_id)
        else:
            self._controller._seen.unmark_started(video_id)
        self._run(self._refresh_archive)

    def publish(self, event: object) -> None:
        """백엔드 사건을 가리고 저장한 다음 화면에 전달한다."""
        event = sanitize_event(event)
        if isinstance(event, ev.RecordingFinished):
            done = event.completed
            with self._results_lock:
                if done.status is CompletionStatus.FAILED and done.output_path is None:
                    self._unsaved_results.pop(done.recording_id, None)
                    self._unsaved_results[done.recording_id] = done
                    if len(self._unsaved_results) > MAX_COMPLETED:
                        self._unsaved_results.pop(next(iter(self._unsaved_results)))
                else:
                    self._unsaved_results.pop(done.recording_id, None)
        if isinstance(event, ev.LogAppended) and self.log_store is not None:
            try:
                self.log_store.append(event.entry)
            except OSError as exc:
                self._warning(f"로그를 저장하지 못했습니다: {exc}", persist=False)
        self.event_ready.emit(event)
        if (self._notifications is not None and isinstance(event, ev.ConnectionChanged)
                and event.state is ConnectionState.CONNECTED):
            self._run(self._notifications.resume)
        if isinstance(event, ev.SettingsChanged):
            if self.log_store is not None:
                try:
                    self.log_store.set_retention_days(event.options.log_retention_days)
                except OSError as exc:
                    self._warning(f"로그 보관 기간을 적용하지 못했습니다: {exc}", persist=False)
            if self._archive_store is not None:
                try:
                    self._archive_store.remember(
                        event.options.output_dir, work_root=event.options.work_root
                    )
                except OSError as exc:
                    self._warning(f"보관함 위치를 저장하지 못했습니다: {exc}")
            self._refresh_archive()
            if self._notifications is not None and event.options.max_recordings != self._notification_capacity:
                self._notification_capacity = event.options.max_recordings
                self._run(self._notifications.resume)

    def _warning(self, message: str, *, persist: bool = True) -> None:
        event = ev.LogAppended(LogEntry(
            at=datetime.now(timezone.utc), severity=Severity.WARNING,
            source="backend", message=message,
        ))
        if persist:
            self.publish(event)
        else:
            self.event_ready.emit(sanitize_event(event))

    def _archive_items(self) -> tuple[CompletedRecording, ...]:
        if self._archive_store is not None:
            recordings = self._archive_store.load()
        else:
            options = self._controller._options
            recordings = load_archive(options.output_dir, work_root=options.work_root)
        # 준비 실패는 기존 state.json을 보호하려고 디스크에 쓰지 않는다.
        # 디스크 원본을 바꾸지 않고 이 세션의 최근 실패만 함께 보여 준다.
        items = {(item.recording_id, item.output_path): item for item in recordings}
        with self._results_lock:
            failures = tuple(self._unsaved_results.values())
        stamp = lambda item: item.finished_at.timestamp() if item.finished_at else 0
        for item in failures:
            key = (item.recording_id, item.output_path)
            if key not in items or stamp(item) >= stamp(items[key]):
                items[key] = item
        result = tuple(sorted(items.values(), key=stamp, reverse=True))
        return self._archive_store.visible(result) if self._archive_store is not None else result

    def _refresh_archive(self) -> None:
        try:
            self.publish(ev.CompletedChanged(self._archive_items()))
            if self._archive_store is not None and self._archive_store.dismiss_error:
                self._warning(self._archive_store.dismiss_error)
        except (OSError, ValueError) as exc:
            self._warning(f"보관함을 불러오지 못했습니다: {exc}")

    def _dismiss_archive(self, command: cmd.DismissArchive) -> None:
        try:
            if self._archive_store is None:
                raise ValueError("보관함 제외목록을 사용할 수 없습니다. 로그를 확인하세요.")
            items = self._archive_items()
            requested = {archive_key(item) for item in command.recordings}
            # 확인창을 띄운 뒤 파일이 복원되거나 같은 영상의 재녹화가 시작될 수 있다.
            selected = tuple(item for item in items
                             if archive_key(item) in requested
                             and not self._controller._recorder.is_recording(item.recording_id)
                             and (not command.missing_only or item.file_missing))
            self._archive_store.dismiss(selected)
            self.publish(ev.CompletedChanged(self._archive_store.visible(items)))
            self.publish(ev.ArchiveDismissFinished(removed_count=len(selected)))
        except (OSError, ValueError) as exc:
            self.publish(ev.ArchiveDismissFinished(error=f"이력을 제거하지 못했습니다: {exc}"))

    def _delete_archive_file(self, command: cmd.DeleteArchiveFile) -> None:
        trashed = False
        try:
            if self._archive_store is None:
                raise ValueError("저장된 보관함을 사용할 수 없습니다. 로그를 확인하세요.")
            if self._controller._recorder.is_recording(command.recording.recording_id):
                raise ValueError("진행 중이거나 병합 중인 녹화는 삭제할 수 없습니다")
            self._archive_store.trash(command.recording)
            trashed = True
            self._archive_store.dismiss((command.recording,))
        except (OSError, ValueError) as exc:
            message = (f"파일은 휴지통으로 이동했지만 이력 저장에 실패했습니다. '이력에서 제거'로 다시 시도하세요: {exc}"
                       if trashed else f"파일을 삭제하지 못했습니다: {exc}")
            result = ev.ArchiveDeleteFinished(file_trashed=trashed, error=message)
        else:
            result = ev.ArchiveDeleteFinished(file_trashed=True, history_removed=True)
        self._refresh_archive()
        self.publish(result)

    def start(self) -> None:
        if self._background and self._worker is None:
            self._worker = threading.Thread(
                target=self._worker_loop, name="yt-rec-backend", daemon=False
            )
            self._worker.start()
        self._run(self._load_notification_history)
        # 디스크에서 되살린 예약을 한 번 알린다. 이후에는 바뀔 때만 보낸다.
        self._run(self._publish_schedules)
        self._run(self._controller.start)
        if self._schedule_waker is not None:
            # 복원된 예약 중 예정 시각이 이미 지난 것은 첫 확인에서 바로 처리된다.
            self._schedule_waker.start()
        if self._poll_interval_ms > 0 and not self._controller.event_only:
            timer = QTimer(self)
            timer.setInterval(self._poll_interval_ms)
            timer.timeout.connect(self._on_poll)
            timer.start()
            self._poll_timer = timer

    def try_begin_idle_shutdown(self) -> bool:
        """Called on the GUI thread; the recorder owns the atomic start barrier."""
        with self._enqueue_lock:
            if self._stopping or self._idle_claimed or self._paste_confirmations:
                return False
            with self._queue.mutex:
                if self._queue.unfinished_tasks:
                    return False  # Counts queued AND already dequeued metadata/bookkeeping work.
            recorder = getattr(self._controller, "_recorder", None)
            claim = getattr(recorder, "try_begin_idle_shutdown", None)
            if claim is None:
                return False

            def reserve():
                if not claim():
                    return False
                self._idle_claimed = True
                return True

            if self._notifications is not None:
                return self._notifications.try_claim_idle(reserve)
            return reserve()

    def cancel_idle_shutdown(self) -> None:
        with self._enqueue_lock:
            if not self._stopping:
                self._controller._recorder.cancel_idle_shutdown()
                self._idle_claimed = False

    def begin_shutdown(self) -> None:
        """GUI 스레드에서 새 작업을 차단하고 종료를 요청한다. 기다리지 않는다."""
        if self._stopping:
            return
        self._stopping = True
        if self._poll_timer is not None:
            self._poll_timer.stop()
        if self._schedule_waker is not None:
            self._schedule_waker.request_stop()
        recorder = getattr(self._controller, "_recorder", None)
        if recorder is not None:
            shutdown = getattr(recorder, "begin_shutdown", None) or getattr(recorder, "stop_all", None)
            if shutdown is not None:
                shutdown()
        if self._background:
            arrivals = []
            while True:
                try:
                    queued = self._queue.get_nowait()
                    self._queue.task_done()
                    if isinstance(queued, ReceivedNotification):
                        arrivals.append(queued)
                except queue.Empty:
                    break
            for arrival in arrivals:
                self._queue.put(arrival)
            self._queue.put(_SENTINEL)

    def stop(self) -> None:
        """종료 요청 뒤 작업 스레드를 기다린다. GUI 밖에서 호출할 수 있다."""
        if not self._stopping:
            if QThread.currentThread() is not self.thread():
                raise RuntimeError("GUI 스레드에서 begin_shutdown()을 먼저 호출하세요")
            self.begin_shutdown()
        recorder = getattr(self._controller, "_recorder", None)
        if self._schedule_waker is not None:
            self._schedule_waker.stop()
        if self._background:
            worker = self._worker
            if worker is not None and worker is not threading.current_thread():
                worker.join()
        if recorder is not None:
            # 종료 요청 당시 API 조회 중이었다면 뒤늦게 생긴 녹화도 멈춘다.
            stop_all = getattr(recorder, "stop_all", None)
            if stop_all is not None:
                stop_all()
            joiner = getattr(recorder, "join_all", None)
            if joiner is not None:
                joiner(timeout=None)
        if self.log_store is not None:
            try:
                self.log_store.close()
            except OSError as exc:
                self._warning(f"로그 파일을 닫지 못했습니다: {exc}", persist=False)

    def tick(self) -> None:
        if not self._controller.event_only:
            self._run(self._controller.tick, coalesce_poll=True)

    def _on_poll(self) -> None:
        self.tick()

    def _run(self, work: Callable[[], None], *, coalesce_poll: bool = False) -> None:
        if self._stopping or self._idle_claimed:
            return
        if not self._background:
            work()
            return
        if coalesce_poll:
            with self._poll_flag:
                if self._poll_pending:
                    return
                self._poll_pending = True

            def wrapped() -> None:
                try:
                    work()
                finally:
                    with self._poll_flag:
                        self._poll_pending = False

            if not self._enqueue(wrapped):
                with self._poll_flag:
                    self._poll_pending = False
            return
        self._enqueue(work)

    def _enqueue(self, work: object) -> bool:
        with self._enqueue_lock:
            if self._stopping or self._idle_claimed:
                return False
            self._queue.put(work)
            return True

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is _SENTINEL:
                self._queue.task_done()
                return
            fn = (lambda: self._record_notification_history(item)) if isinstance(item, ReceivedNotification) else item
            assert callable(fn)
            try:
                fn()
            except Exception as exc:
                # 한 명령의 실패가 이후 로그인·녹화 명령까지 끊지 않게 한다.
                self._warning(f"백엔드 작업을 완료하지 못했습니다: {exc}")
            finally:
                self._queue.task_done()


def create_backend_source(
    *,
    background: bool = True,
    poll_interval: float | None = None,
    event_only: bool = True,
    browser: object | None = None,
) -> BackendSource:
    """생산용 소스는 알림 전용이다. 수신기 수명주기는 app이 소유한다.

    event_only=False는 기존 내부 통합용 호환 옵션이며 일반 실행은 쓰지 않는다.
    수신기 오류 시에도 폴링으로 전환하지 않는다.
    """

    if event_only and not background:
        raise ValueError("이벤트 전용 소스는 백그라운드 작업 스레드가 필요합니다")

    box: dict[str, BackendSource] = {}
    seen = FileSeenStore()
    startup_warnings: list[str] = []

    def emit(event: object) -> None:
        box["source"].publish(event)

    def on_result(video_id: str, ok: bool) -> None:
        box["source"].recording_finished(video_id, ok)

    options = load_settings()
    if not default_settings_path().exists():
        try:
            options.output_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            startup_warnings.append(f"기본 녹화 폴더를 만들지 못했습니다. 설정에서 폴더를 선택하세요: {exc}")
    recorder = EngineRecorder(
        options, emit, on_result=on_result,
        on_progress=lambda event: box["source"].recording_progress(event),
    )  # type: ignore[arg-type]

    def persist_settings(updated: RecordingOptions) -> None:
        previous = recorder.options
        autostart_changed = updated.autostart != previous.autostart
        if autostart_changed:
            from yt_rec.desktop import set_autostart

            set_autostart(updated.autostart)
        try:
            save_settings(updated)
        except OSError:
            if autostart_changed:
                set_autostart(previous.autostart)
            raise

    effective_interval = options.poll_interval_seconds if poll_interval is None else poll_interval

    def youtube_factory(credentials: object) -> YouTubeApi:
        return YouTubeApi(session_from_credentials(credentials))

    controller = WatchController(
        emit=emit,  # type: ignore[arg-type]
        auth=GoogleAuth() if browser is None else None,
        tokens=default_token_store() if browser is None else None,
        selection=FileSelectionStore(),
        recorder=recorder,
        youtube_factory=youtube_factory,  # type: ignore[arg-type]
        poll_interval=effective_interval,
        seen=seen,
        options=options,
        settings_saver=persist_settings,
        event_only=event_only,
        browser=browser,
    )
    source = BackendSource(
        controller,
        background=background,
        # 짧은 타이머는 일정을 확인할 뿐 API는 controller가 실제 간격대로 호출한다.
        poll_interval_ms=1000 if effective_interval > 0 else 0,
        notification_history_store=NotificationHistoryStore(default_settings_path().with_name("notification-history.json")),
        schedule_store=FileScheduleStore(default_settings_path().with_name("upcoming_lives.json")),
    )
    try:
        source._archive_store = ArchiveStore()
    except (OSError, ValueError) as exc:
        startup_warnings.append(f"저장된 보관함 위치를 불러오지 못했습니다. 현재 폴더만 표시합니다: {exc}")
    try:
        source.log_store = LogStore(retention_days=options.log_retention_days)
    except OSError as exc:
        startup_warnings.append(f"로그 파일을 열지 못했습니다: {exc}")
    # attach 뒤에 전달해야 첫 경고가 사라지지 않는다.
    for message in startup_warnings:
        QTimer.singleShot(0, lambda message=message: source._warning(message))
    box["source"] = source
    return source
