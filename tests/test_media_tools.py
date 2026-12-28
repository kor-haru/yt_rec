import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from yt_rec.recording import binaries, merge


def blocked():
    error = OSError("policy")
    error.winerror = 4551
    return error


@pytest.fixture
def installs(tmp_path, monkeypatch):
    first, second = tmp_path / "first", tmp_path / "second"
    for directory in (first, second):
        directory.mkdir()
        for name in ("ffmpeg.exe", "ffprobe.exe"):
            (directory / name).touch()
    monkeypatch.setattr(binaries, "_WINDOWS", True)
    monkeypatch.setattr(binaries, "_bundle_dirs", lambda: [])
    monkeypatch.setenv("PATH", os.pathsep.join(map(str, (first, first, second))))
    monkeypatch.setenv("YT_REC_YTDLP", str(first / "ffmpeg.exe"))
    monkeypatch.delenv("YT_REC_FFMPEG", raising=False)
    monkeypatch.delenv("YT_REC_FFPROBE", raising=False)
    return first, second


def test_preflight_rejects_blocked_candidate_without_running_cwd(installs, monkeypatch, tmp_path):
    first, second = installs
    monkeypatch.chdir(tmp_path)
    (tmp_path / "ffprobe.exe").touch()
    monkeypatch.setenv("PATH", os.pathsep.join((".", str(tmp_path), os.environ["PATH"])))
    calls = []

    def run(argv, **options):
        exe = Path(argv[0])
        calls.append(exe)
        assert argv[1:] == ["-version"] and options["check"] and 0 < options["timeout"] <= 5
        if exe == first / "ffprobe.exe":
            raise blocked()
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", run)
    tools = binaries.resolve_toolchain()
    assert tools.ffmpeg_dir == second and tools.ffprobe == second / "ffprobe.exe"
    assert len(calls) == 4 and all(p.parent in installs for p in calls)


def test_trusted_bundle_directory_may_be_the_cwd(installs, monkeypatch):
    first, _ = installs
    monkeypatch.chdir(first)
    monkeypatch.setattr(binaries, "_bundle_dirs", lambda: [first])
    monkeypatch.setattr(subprocess, "run", MagicMock())
    tools = binaries.resolve_toolchain()
    assert tools.ffmpeg_dir == first and tools.ffprobe.parent == first


def test_blocked_override_is_not_silently_replaced(installs, monkeypatch):
    first, _ = installs
    pinned = first / "ffmpeg.exe"
    monkeypatch.setenv("YT_REC_FFMPEG", str(pinned))
    run = MagicMock(side_effect=blocked())
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(binaries.BinaryNotFoundError, match="WinError 4551"):
        binaries.resolve_toolchain()
    with pytest.raises(binaries.MediaToolBlockedError, match="WinError 4551"):
        merge._run([str(pinned), "-v", "error"])
    assert [c.args[0][0] for c in run.call_args_list if c.args[0][0].endswith("ffmpeg.exe")] == [str(pinned)] * 2


@pytest.mark.parametrize("tool", ["ffmpeg.exe", "ffprobe.exe"])
def test_late_policy_denial_retries_exact_media_command_once(installs, monkeypatch, tool):
    first, second = installs
    argv = [str(first / tool), "-i", "my movie.mp4"]
    success = subprocess.CompletedProcess(argv, 0)
    run = MagicMock(side_effect=[blocked(), success])
    monkeypatch.setattr(subprocess, "run", run)
    assert merge._run(argv, timeout=42) is success
    assert [c.args[0] for c in run.call_args_list] == [argv, [str(second / tool), *argv[1:]]]
    assert run.call_args.kwargs["timeout"] == 42


def test_no_retry_on_unrelated_oserror(installs, monkeypatch):
    first, _ = installs
    run = MagicMock(side_effect=PermissionError("ordinary access denied"))
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(PermissionError):
        merge._run([str(first / "ffmpeg.exe")])
    assert run.call_count == 1


def test_packet_scan_retries_blocked_launch(installs, monkeypatch, tmp_path):
    first, second = installs
    tools = binaries.Toolchain(Path("yt-dlp"), first / "ffmpeg.exe", first / "ffprobe.exe")
    proc = MagicMock()
    proc.__enter__.return_value = proc
    proc.stdout = [b"0,0", b"1,1"]
    proc.wait.return_value = 0
    popen = MagicMock(side_effect=[blocked(), proc])
    monkeypatch.setattr(subprocess, "Popen", popen)
    scan = merge._scan_video_packets(tmp_path / "clip.mp4", tools, timeout=None)
    assert scan and scan[0] == 2
    assert popen.call_args.args[0][0] == str(second / "ffprobe.exe")


def test_exhausted_policy_failure_is_not_corrupted_media(installs, monkeypatch, tmp_path):
    first, _ = installs
    tools = binaries.Toolchain(Path("yt-dlp"), first / "ffmpeg.exe", first / "ffprobe.exe")
    run = MagicMock(side_effect=blocked())
    monkeypatch.setattr(subprocess, "run", run)
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"kept")
    verification = merge.verify_media(path, tools)
    assert not verification.playable and "WinError 4551" in verification.issues[0]
    assert run.call_count == 2 and path.read_bytes() == b"kept"


def test_policy_retry_reads_winning_part_without_replacing_either_file(tmp_path):
    original = tmp_path / "video.f137.mp4"
    part = tmp_path / "video.f137.mp4.part"
    original.write_bytes(b"small")
    part.write_bytes(b"larger")
    assert merge.find_intermediates(tmp_path, "video", preserve_parts=True) == [part]
    assert merge._format_id_of(part) == "137"
    assert original.read_bytes() == b"small" and part.read_bytes() == b"larger"
