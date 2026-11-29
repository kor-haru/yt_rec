"""Small Qt adapter for the source updater; all installation work stays off GUI."""

from __future__ import annotations

import os
import threading
import time

from PySide6.QtCore import QObject, QTimer, Signal

from . import updates


class UpdateSession(QObject):
    changed = Signal(str)
    _finished = Signal(object, str)

    def __init__(self, desktop):
        super().__init__(desktop)
        self.desktop = desktop
        self.running_commit = updates.current_commit(updates.source_root())
        self._worker = None
        self._closed = False
        self._commit = None
        self._job = None
        self._helper = None
        self._helper_started = 0.0
        self._armed = False
        self.changed.connect(desktop.context.window.statusBar().showMessage)
        self._finished.connect(self._on_finished)
        self._periodic = QTimer(self)
        self._periodic.setInterval(updates.CHECK_INTERVAL_MS)
        self._periodic.timeout.connect(self.check)
        self._idle = QTimer(self)
        self._idle.setInterval(1000)
        self._idle.timeout.connect(self._restart_when_idle)

    def start(self):
        self._periodic.start()
        QTimer.singleShot(30_000, self.check)

    def check(self):
        if self._closed or self._worker is not None or self._commit is not None:
            return
        self.changed.emit("업데이트 확인 중…")

        def work():
            commit, error = None, ""
            try:
                commit = updates.prepare_update(updates.source_root(), self.running_commit,
                                                updates.update_directory(), self.changed.emit)
            except Exception as exc:
                error = str(exc) if isinstance(exc, updates.UpdateError) else "업데이트 준비에 실패했습니다. 기존 버전을 유지합니다."
            if not self._closed:
                self._finished.emit(commit, error)

        self._worker = threading.Thread(target=work, name="yt-rec-update", daemon=True)
        self._worker.start()

    def _on_finished(self, commit, error):
        self._worker = None
        if self._closed:
            return
        if error:
            self.changed.emit(error)
            return
        if commit is None:
            self.changed.emit("최신 버전입니다.")
            return
        self._commit = commit
        self.changed.emit("새 버전 설치 완료 — 녹화·저장 종료 후 자동 재실행합니다.")
        self._idle.start()

    def _restart_when_idle(self):
        context = self.desktop.context
        if self._closed or self.desktop.stopped or context.window.exiting:
            return
        if context.state.recordings:
            return  # The GUI's batched completion must also clear before request_exit().
        source = context.source
        claim = getattr(source, "try_begin_idle_shutdown", None)
        if claim is None:
            self.stop()
            return
        try:
            if self._job is None:
                self._job, self._helper = updates.prepare_handoff(self._commit, getattr(self.desktop, "startup_args", []))
                self._helper_started = time.monotonic()
                return
            if self._helper.poll() is not None:
                raise updates.UpdateError("재실행 도우미가 준비되지 않았습니다. 앱을 유지합니다.")
            ready = self._job.with_suffix(".ready")
            if not ready.exists():
                if time.monotonic() - self._helper_started > 30:
                    raise updates.UpdateError("재실행 도우미 준비 시간이 초과됐습니다. 앱을 유지합니다.")
                return
            data = updates._json(ready)
            if data.get("nonce") != self._job.stem.removeprefix("handoff-"):
                raise updates.UpdateError("재실행 도우미 식별자가 다릅니다.")
            if not claim():
                return
            try:
                updates._write(self._job.with_suffix(".go"), {"nonce": data["nonce"]})
            except Exception:
                source.cancel_idle_shutdown()
                raise
            self._armed = True
            self.stop()
            context.window.request_exit()
        except Exception as exc:
            if self._armed:
                self.stop()
            else:
                self._cancel_pending()
                self._idle.stop()
                self._commit = self._job = self._helper = None
            self.changed.emit(str(exc) if isinstance(exc, updates.UpdateError) else "안전하게 재실행하지 못해 앱을 유지합니다.")

    def stop(self):
        self._closed = True
        self._periodic.stop()
        self._idle.stop()
        self._cancel_pending()

    def _cancel_pending(self):
        if self._job is not None and not self._armed:
            try:
                updates._write(self._job.with_suffix(".cancel"), {})
            except OSError:
                pass


def create_update_session(desktop):
    if not updates.supported() or os.environ.pop("YT_REC_UPDATE_NO_CHECK", None) == "1":
        return None
    try:
        session = UpdateSession(desktop)
        last = updates.update_directory() / "last-result.json"
        if last.is_file():
            result = updates._json(last)
            if result.get("ok") is False:
                desktop.context.window.statusBar().showMessage(result.get("message", "업데이트 재실행을 확인하세요."))
        return session
    except (OSError, ValueError, updates.UpdateError):
        desktop.context.window.statusBar().showMessage("이 실행 환경에서는 자동 업데이트를 준비하지 못했습니다. Git/uv 설치를 확인하세요.")
        return None
