"""외부 실행 파일(yt-dlp, ffmpeg, ffprobe) 경로를 한 곳에서 해결한다.

독립 실행형 앱은 함께 배포한 도구를 먼저 사용하고 소스 실행은 PATH에서 찾는다.

환경 변수로 개별 경로를 덮어쓸 수 있다 (개발·테스트용):
``YT_REC_YTDLP``, ``YT_REC_FFMPEG``, ``YT_REC_FFPROBE``.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

__all__ = [
    "BinaryNotFoundError",
    "MediaToolBlockedError",
    "Toolchain",
    "find_executable",
    "resolve_toolchain",
]

#: 논리 이름 -> (실행 파일 이름, 환경 변수 이름)
_TOOLS = {
    "ytdlp": ("yt-dlp", "YT_REC_YTDLP"),
    "ffmpeg": ("ffmpeg", "YT_REC_FFMPEG"),
    "ffprobe": ("ffprobe", "YT_REC_FFPROBE"),
}
_WINDOWS = os.name == "nt"
_log = logging.getLogger(__name__)
_T = TypeVar("_T")


class MediaToolBlockedError(RuntimeError):
    """Windows refused to launch a media tool, not a failure of the input media."""

    winerror = 4551

    def __init__(self, path: Path) -> None:
        super().__init__(f"[WinError 4551] Windows 앱 제어 정책에서 실행을 차단했습니다: {path}")


class BinaryNotFoundError(RuntimeError):
    """필요한 외부 실행 파일을 찾지 못했다."""

    def __init__(self, tool: str, executable: str, *, detail: str = "") -> None:
        super().__init__(
            (detail or f"{executable}을(를) 찾을 수 없다.") + " PATH에 설치하거나 "
            f"{_TOOLS[tool][1]} 환경 변수로 경로를 지정하라."
        )
        self.tool = tool
        self.executable = executable


@dataclass(frozen=True)
class Toolchain:
    """녹화에 필요한 실행 파일 경로 묶음."""

    ytdlp: Path
    ffmpeg: Path
    ffprobe: Path

    @property
    def ffmpeg_dir(self) -> Path:
        """yt-dlp ``--ffmpeg-location`` 에 넘길 디렉터리."""
        return self.ffmpeg.parent


def _bundle_dirs() -> list[Path]:
    """번들된 실행 파일을 찾을 후보 디렉터리.

    PyInstaller의 내부 경로와 실행 파일 옆 ``bin/`` 을 후보로 본다.
    """
    dirs: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        dirs.append(Path(meipass) / "bin")
        dirs.append(Path(meipass))
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        if sys.platform == "darwin" and exe_dir.name == "MacOS":
            dirs.append(exe_dir.parent / "Helpers")
        dirs.append(exe_dir / "bin")
        dirs.append(exe_dir)
    return dirs


def prepare_bundled_environment() -> None:
    """Let bundled yt-dlp find its bundled Deno runtime as a child process."""
    directories = [str(path) for path in _bundle_dirs() if path.name in ("bin", "Helpers") and path.is_dir()]
    if directories:
        os.environ["PATH"] = os.pathsep.join([*directories, os.environ.get("PATH", "")])


def find_executable(tool: str, *, search_dirs: list[Path] | None = None) -> Path | None:
    """``tool`` (논리 이름)의 실행 파일 경로를 찾는다. 없으면 ``None``.

    탐색 순서: 환경 변수 → 호출자가 준 디렉터리 → 번들 디렉터리 → PATH.
    """
    try:
        executable, env_var = _TOOLS[tool]
    except KeyError:  # pragma: no cover - 프로그래밍 오류
        raise ValueError(f"알 수 없는 도구: {tool}") from None

    override = os.environ.get(env_var)
    if override:
        candidate = Path(override)
        if candidate.is_file():
            return candidate
        found = shutil.which(override)
        return Path(found) if found else None

    for directory in list(search_dirs or []) + _bundle_dirs():
        found = shutil.which(executable, path=str(directory))
        if found:
            return Path(found)

    found = shutil.which(executable)
    return Path(found) if found else None


def _media_candidates(tool: str, search_dirs: list[Path] | None = None) -> Iterator[Path]:
    executable, env_var = _TOOLS[tool]
    override = os.environ.get(env_var)
    if override:
        path = Path(override)
        if path.is_absolute():
            if path.is_file():
                yield path
            return
        if path.name != override:
            return
        executable = override
    # Never let the current working directory or a relative PATH entry supply a fallback.
    filename = executable if executable.lower().endswith(".exe") else executable + ".exe"
    dirs = [] if override else list(search_dirs or []) + _bundle_dirs()
    cwd = Path.cwd()
    dirs.extend(
        Path(entry) for entry in os.get_exec_path()
        if os.path.isabs(entry) and Path(os.path.abspath(entry)) != cwd
    )
    for directory in dict.fromkeys(dirs):
        if directory.is_absolute():
            path = directory / filename
            if path.is_file():
                yield path


def _working_media_tools(search_dirs: list[Path] | None) -> dict[str, Path]:
    # yt-dlp takes one --ffmpeg-location for both tools. Prefer a working pair,
    # but retain split installations if no directory provides both.
    candidates: dict[Path, dict[str, Path]] = {}
    for tool in ("ffmpeg", "ffprobe"):
        for path in _media_candidates(tool, search_dirs):
            candidates.setdefault(path.parent, {})[tool] = path
    working: dict[str, Path] = {}
    errors: dict[str, str] = {}
    for group in candidates.values():
        pair: dict[str, Path] = {}
        for tool, path in group.items():
            if tool in working and len(group) == 1:
                continue
            try:
                subprocess.run(
                    [str(path), "-version"], stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=5, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except (OSError, subprocess.SubprocessError) as exc:
                _log.warning("Media tool preflight failed: %s: %s", path, exc)
                if getattr(exc, "winerror", None) == 4551:
                    errors[tool] = str(MediaToolBlockedError(path))
                else:
                    errors.setdefault(tool, f"{path} 실행 검사 실패: {exc}")
                continue
            pair[tool] = path
            working.setdefault(tool, path)
        if len(pair) == 2:
            return pair
    for tool in ("ffmpeg", "ffprobe"):
        if tool not in working:
            raise BinaryNotFoundError(tool, tool, detail=errors.get(tool, ""))
    return working


def launch_media(argv: list[str], launch: Callable[[list[str]], _T]) -> _T:
    """Retry only a denied process launch, never a started command or media error."""
    try:
        return launch(argv)
    except OSError as exc:
        if not _WINDOWS or getattr(exc, "winerror", None) != 4551:
            raise
        blocked = Path(argv[0])
        tool = blocked.stem.lower()
        if tool in ("ffmpeg", "ffprobe") and not os.environ.get(_TOOLS[tool][1]):
            for path in _media_candidates(tool):
                if path == blocked:
                    continue
                _log.warning("WinError 4551: %s blocked; retrying with %s", blocked, path)
                try:
                    return launch([str(path), *argv[1:]])
                except OSError as retry:
                    if getattr(retry, "winerror", None) != 4551:
                        raise
        raise MediaToolBlockedError(blocked) from exc


def resolve_toolchain(*, search_dirs: list[Path] | None = None) -> Toolchain:
    """세 실행 파일을 모두 해결한다. 하나라도 없으면 :class:`BinaryNotFoundError`."""
    resolved: dict[str, Path] = _working_media_tools(search_dirs) if _WINDOWS else {}
    for tool, (executable, _) in _TOOLS.items():
        if tool in resolved:
            continue
        path = find_executable(tool, search_dirs=search_dirs)
        if path is None:
            raise BinaryNotFoundError(tool, executable)
        resolved[tool] = path
    return Toolchain(**resolved)
