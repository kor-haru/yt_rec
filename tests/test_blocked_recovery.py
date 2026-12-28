"""Windows 앱 제어가 녹화 후처리만 막은 경우에 한한 복구."""

import json
import os
from pathlib import Path

import pytest

from yt_rec.recording import (
    BinaryNotFoundError,
    LiveMetadata,
    MediaVerification,
    RecordingEngine,
    RecordingOptions,
    RecordingResult,
    RecordingStatus,
    SourceSelection,
    Toolchain,
)
from yt_rec.recording import engine as module
from yt_rec.recording.binaries import MediaToolBlockedError

VID = "zoYkEERlM0w"
BLOCKED = "병합 검증 실패: ffprobe 실패: [WinError 4551] 차단됨"


@pytest.fixture
def engine(tmp_path, monkeypatch):
    recorder = RecordingEngine(
        RecordingOptions(output_dir=tmp_path / "out", filename_template="[영상제목]"),
        toolchain=Toolchain(Path("yt-dlp"), Path("ffmpeg"), Path("ffprobe")),
        ownership_root=tmp_path / "locks",
    )
    monkeypatch.setattr(recorder, "_verify", lambda path: MediaVerification(path, True, True))
    return recorder


def failed(engine, message=BLOCKED, *, output=None):
    work = engine.work_dir_for(VID)
    result = RecordingResult(
        video_id=VID,
        status=RecordingStatus.FAILED,
        metadata=LiveMetadata(video_id=VID, title="original", channel="test"),
        work_dir=work,
        message=message,
        output_path=output,
        started_at=123,
    )
    engine._save_state(work, result)
    return work


def test_verify_without_downloading_or_overwriting_existing_output(engine):
    work = failed(engine)
    (work / f"{VID}.mp4").write_bytes(b"new")
    existing = engine.options.output_dir / "original.mp4"
    existing.write_bytes(b"manual")
    result, = engine.recover_pending()
    assert result.status == RecordingStatus.COMPLETED
    assert result.metadata.title == "original"
    assert result.started_at == 123 and not result.stalled
    assert result.output_path.read_bytes() == b"new"
    assert existing.read_bytes() == b"manual"
    assert engine.recover_pending() == []
    assert len(list(existing.parent.glob("*.mp4"))) == 2


def test_repeated_merge_block_keeps_sources_even_after_success(engine, monkeypatch):
    work = failed(engine, "병합 실패: [WinError 4551] 차단됨")
    track = work / f"{VID}.f137.mp4.part"
    track.write_bytes(b"track")
    monkeypatch.setattr(
        module, "select_merge_sources",
        lambda paths, *_a, **_kw: SourceSelection(tuple(paths), ("0:v:0",)),
    )

    def blocked(*args, **kwargs):
        raise MediaToolBlockedError(Path("ffmpeg.exe"))

    def merge(sources, destination, *args, **kwargs):
        destination.write_bytes(sources[0].read_bytes())
        return destination

    monkeypatch.setattr(module, "merge_streams", blocked)
    blocked_result, = engine.recover_pending()
    assert "후처리 보류" in blocked_result.message and "WinError 4551" in blocked_result.message
    monkeypatch.setattr(module, "merge_streams", merge)
    result, = engine.recover_pending()
    assert result.status == RecordingStatus.COMPLETED
    assert result.output_path.read_bytes() == b"track"
    assert engine.recover_pending() == []
    assert track.read_bytes() == b"track"


@pytest.mark.parametrize("reason", ["other", "download", "output", "locked", "empty", "archive"])
def test_no_unrelated_retry(engine, reason):
    message = {"other": "병합 실패: [WinError 5]", "download": "녹화 실패: [WinError 4551]"}
    work = failed(engine, message.get(reason, BLOCKED), output=Path("saved.mp4") if reason == "output" else None)
    if reason != "empty":
        (work / f"{VID}.mp4").write_bytes(b"track")
    if reason == "locked":
        (work / "owner.lock").write_text(json.dumps({"pid": os.getpid()}))
    if reason == "archive":
        work = work.rename(work.with_name(f"{VID}.failed-261012"))
    before = (work / "state.json").read_bytes()
    assert engine.recover_pending() == []
    assert before == (work / "state.json").read_bytes()


def test_toolchain_still_blocked_does_not_modify_failure(engine, monkeypatch):
    def blocked():
        raise BinaryNotFoundError("ffprobe", "ffprobe.exe", detail="[WinError 4551]")

    work = failed(engine)
    track = work / f"{VID}.mp4"
    track.write_bytes(b"track")
    before = (work / "state.json").read_bytes()
    monkeypatch.setattr(module, "resolve_toolchain", blocked)
    engine._toolchain = None
    assert engine.recover_pending() == []
    assert "WinError 4551" in engine.record(VID, fresh=True).message
    assert before == (work / "state.json").read_bytes()
    assert track.read_bytes() == b"track"


def test_blocked_verification_retries_once_per_recovery(engine, monkeypatch):
    work = failed(engine)
    video = work / f"{VID}.mp4"
    video.write_bytes(b"track")
    with monkeypatch.context() as patch:
        patch.setattr(
            engine, "_verify",
            lambda path: MediaVerification(path, False, False, issues=("[WinError 4551]",)),
        )
        blocked, = engine.recover_pending()
    assert blocked.status == RecordingStatus.FAILED and "후처리 보류" in blocked.message
    assert video.read_bytes() == b"track"
    success, = engine.recover_pending()
    assert success.status == RecordingStatus.COMPLETED


@pytest.mark.integration
def test_recover_real_parts_without_renaming_or_deleting_them(tmp_path, toolchain, sample_streams):
    recorder = RecordingEngine(
        RecordingOptions(output_dir=tmp_path / "out"),
        toolchain=toolchain, ownership_root=tmp_path / "locks",
    )
    work = failed(recorder, "병합 실패: [WinError 4551] 차단됨")
    parts = [work / f"{VID}.f137.mp4.part", work / f"{VID}.f140.m4a.part"]
    for part, source in zip(parts, sample_streams):
        part.write_bytes(source.read_bytes())
    result, = recorder.recover_pending()
    assert result.status == RecordingStatus.COMPLETED, result.message
    assert result.output_path.is_file()
    assert recorder.recover_pending() == []
    for part, source in zip(parts, sample_streams):
        assert part.read_bytes() == source.read_bytes()
