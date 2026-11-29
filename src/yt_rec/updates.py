"""Windows source updates: prepare elsewhere, then hand off only after idle exit.

The fixed repository's main branch is executable code trusted by the user. This
is not a release updater and never modifies the running checkout/environment.
"""

from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

REPOSITORY = "https://github.com/kor-haru/yt_rec.git"
SHA = re.compile(r"[0-9a-f]{40}")
CHECK_INTERVAL_MS = 60 * 60 * 1000


class UpdateError(Exception):
    pass


def update_directory() -> Path:
    from .recording.options import default_settings_path
    return default_settings_path().parent / "updates"


def source_root() -> Path:
    return Path(__file__).resolve().parents[2]


def bootstrap_root(root: Path | None = None) -> Path:
    root = root or source_root()
    try:
        manifest = _json(root / "prepared.json")
        if manifest.get("repository") != REPOSITORY:
            return root
        original = Path(manifest["bootstrap_root"])
        if (original / "src/yt_rec/app.py").is_file():
            return original
    except (OSError, ValueError, KeyError, TypeError, UpdateError):
        pass
    return root


def supported() -> bool:
    return sys.platform == "win32" and not getattr(sys, "frozen", False)


def _json(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise UpdateError("업데이트 상태 파일이 올바르지 않습니다.")
    return data


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


def _command(arguments: list[str], *, cwd: Path | None = None,
             env: dict | None = None, timeout: int = 600) -> str:
    try:
        result = subprocess.run(arguments, cwd=cwd, env=env, capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=timeout,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        raise UpdateError("업데이트 명령을 실행하지 못했습니다. Git/uv 설치와 네트워크를 확인하세요.") from None
    if result.returncode:
        # Tool output can contain credential-bearing proxy/remote URLs.
        raise UpdateError("업데이트 설치 또는 검증이 실패했습니다. 기존 버전을 유지합니다.")
    return result.stdout.strip()


def current_commit(root: Path) -> str:
    commit = _command(["git", "-C", str(root), "rev-parse", "HEAD"], timeout=30)
    if not SHA.fullmatch(commit):
        raise UpdateError("현재 소스의 커밋을 확인하지 못했습니다.")
    return commit


def _base_python() -> Path:
    executable = Path(getattr(sys, "_base_executable", sys.executable)).resolve()
    return executable.with_name("python.exe") if sys.platform == "win32" else executable


def candidate_path(base: Path, commit: str) -> Path:
    if not isinstance(commit, str) or not SHA.fullmatch(commit):
        raise UpdateError("업데이트 커밋 식별자가 올바르지 않습니다.")
    root = base / "versions" / commit
    if root.is_symlink() or root.resolve() != base.resolve() / "versions" / commit:
        raise UpdateError("업데이트 경로가 관리 폴더 밖을 가리킵니다.")
    return root


def candidate(base: Path, commit: str) -> Path:
    root = candidate_path(base, commit)
    manifest = _json(root / "prepared.json")
    if (manifest.get("commit") != commit or manifest.get("repository") != REPOSITORY
            or not (root / "src/yt_rec/app.py").is_file()
            or not (root / ".venv/Lib/site-packages").is_dir()):
        raise UpdateError("검증된 업데이트 설치를 찾지 못했습니다.")
    return root


def environment(root: Path, *, bypass: bool = True) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join((str(root / "src"), str(root / ".venv/Lib/site-packages")))
    env["PYTHONUTF8"] = "1"
    env.pop("PYTHONHOME", None)
    env.pop("VIRTUAL_ENV", None)
    if bypass:
        env["YT_REC_UPDATE_BYPASS"] = "1"
    for name in ("YT_REC_UPDATE_JOB", "YT_REC_UPDATE_READY", "YT_REC_UPDATE_NO_CHECK"):
        env.pop(name, None)
    return env


def prepare_update(root: Path, running_commit: str, base: Path, progress=lambda _text: None) -> str | None:
    """Public staging seam; base can be a temporary directory for offline/CI proof."""
    latest = _command(["git", "ls-remote", REPOSITORY, "refs/heads/main"], timeout=60).split()
    if len(latest) != 2 or latest[1] != "refs/heads/main" or not SHA.fullmatch(latest[0]):
        raise UpdateError("GitHub main 커밋을 확인하지 못했습니다.")
    commit = latest[0]
    if commit == running_commit:
        return None
    target = candidate_path(base, commit)
    if (target / "prepared.json").is_file():
        candidate(base, commit)
        return commit
    if target.exists():
        raise UpdateError("같은 버전의 설치 폴더가 이미 있어 덮어쓰지 않았습니다.")
    target.parent.mkdir(parents=True, exist_ok=True)
    # A user exit may leave an installer alive. Its unique directory is never reused
    # or removed by the next app, and only a complete candidate is published.
    with tempfile.TemporaryDirectory(prefix=".staging-", dir=base) as temporary:
        staging = Path(temporary) / "source"
        progress("새 버전 다운로드 중 — 녹화는 계속됩니다.")
        _command(["git", "clone", "--depth", "1", "--branch", "main", "--single-branch",
                  "--", REPOSITORY, str(staging)])
        if current_commit(staging) != commit:
            raise UpdateError("다운로드 중 main이 변경됐습니다. 다음 확인 때 다시 시도합니다.")
        progress("새 버전 설치 중 — 녹화는 계속됩니다.")
        uv = shutil.which("uv")
        if uv is None:
            raise UpdateError("백그라운드 설치에 필요한 uv를 찾지 못했습니다.")
        install_env = environment(staging)
        install_env["UV_PROJECT_ENVIRONMENT"] = str(staging / ".venv")
        install_env.pop("VIRTUAL_ENV", None)
        install_env.pop("PYTHONHOME", None)
        _command([uv, "sync", "--project", str(staging), "--frozen", "--no-dev",
                  "--no-install-project", "--python", str(_base_python()), "--no-python-downloads"],
                 env=install_env, timeout=1200)
        progress("새 버전 검사 중 — 녹화는 계속됩니다.")
        # Existing smoke has temporary settings, in-memory WebEngine and synthetic media.
        report = Path(temporary) / "smoke.json"
        env = environment(staging)
        env["QT_QPA_PLATFORM"] = "offscreen"
        _command([str(_base_python()), "-m", "yt_rec", "--smoke-test", str(report)],
                 cwd=staging, env=env, timeout=180)
        if _json(report).get("ok") is not True:
            raise UpdateError("새 버전 실행 검증에 실패했습니다. 기존 버전을 유지합니다.")
        _write(staging / "prepared.json", {"commit": commit, "repository": REPOSITORY,
                                          "bootstrap_root": str(bootstrap_root(root))})
        if target.exists():
            candidate(base, commit)  # A concurrent complete installer won; leave it alone.
        else:
            staging.rename(target)
    return commit


def _launch(root: Path, *, job: Path | None = None, no_check: bool = False, argv: list[str] | None = None):
    env = environment(root)
    if job is not None:
        env["YT_REC_UPDATE_JOB"] = str(job)
    if no_check:
        env["YT_REC_UPDATE_NO_CHECK"] = "1"
    executable = _base_python().with_name("pythonw.exe")
    return subprocess.Popen([str(executable), "-m", "yt_rec", *(argv or [])], cwd=root, env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))


def route_active(argv: list[str]) -> bool:
    """An unchanged source launcher follows the activated version in a fresh process."""
    if not supported() or os.environ.get("YT_REC_UPDATE_BYPASS") == "1":
        return False
    base = update_directory()
    try:
        active = _json(base / "active.json")
        root = candidate(base, active.get("commit"))
        if root == source_root():
            return False
        process = _launch(root, argv=argv)
        # A definitely failed launch may fall back; a living/ambiguous one must not duplicate.
        try:
            exit_code = process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            return True
        if exit_code == 0:
            return True  # A duplicate launch raises the healthy existing primary and exits 0.
        (base / "active.json").unlink(missing_ok=True)
    except (OSError, ValueError, UpdateError):
        return False
    return False


class WindowsProcess:
    """A handle pins one process generation, including when its PID gets reused."""

    def __init__(self, pid: int, expected: int | None = None):
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        self.kernel.OpenProcess.restype = ctypes.c_void_p
        self.kernel.GetProcessTimes.argtypes = [ctypes.c_void_p, *([ctypes.POINTER(ctypes.c_ulonglong)] * 4)]
        self.kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        self.kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        self.handle = self.kernel.OpenProcess(0x100000 | 0x1000, False, pid)
        if not self.handle:
            raise UpdateError("기존 프로세스 식별에 실패했습니다.")
        times = [ctypes.c_ulonglong() for _ in range(4)]
        if not self.kernel.GetProcessTimes(self.handle, *(ctypes.byref(value) for value in times)):
            self.close()
            raise UpdateError("기존 프로세스 생성 시각을 확인하지 못했습니다.")
        self.created = times[0].value
        if expected is not None and self.created != expected:
            self.close()
            raise UpdateError("기존 프로세스가 바뀌어 재실행을 취소했습니다.")

    def exited(self) -> bool:
        result = self.kernel.WaitForSingleObject(self.handle, 0)
        if result not in (0, 258):
            raise UpdateError("기존 프로세스 종료 여부를 확인하지 못했습니다.")
        return result == 0

    def close(self):
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


def _job(path: Path) -> tuple[dict, Path]:
    base = update_directory().resolve()
    if path.parent.resolve() != base or not re.fullmatch(r"handoff-[0-9a-f]{32}\.json", path.name):
        raise UpdateError("재실행 요청 경로가 올바르지 않습니다.")
    data = _json(path)
    if data.get("nonce") != path.stem.removeprefix("handoff-"):
        raise UpdateError("재실행 요청 식별자가 일치하지 않습니다.")
    candidate(base, data.get("commit"))
    return data, base


def prepare_handoff(commit: str, argv: list[str] | None = None) -> tuple[Path, object]:
    base = update_directory()
    candidate(base, commit)
    pinned = WindowsProcess(os.getpid())
    try:
        nonce = uuid.uuid4().hex
        path = base / f"handoff-{nonce}.json"
        _write(path, {"nonce": nonce, "commit": commit, "pid": os.getpid(),
                      "created": pinned.created, "previous_root": str(source_root()), "argv": argv or []})
    finally:
        pinned.close()
    process = subprocess.Popen([str(_base_python().with_name("pythonw.exe")), "-m", "yt_rec.updates", str(path)],
                               cwd=source_root(), env=environment(source_root()), stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                               | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    return path, process


def acknowledge_startup() -> None:
    value = os.environ.pop("YT_REC_UPDATE_JOB", None)
    if not value:
        return
    path = Path(value)
    data, base = _job(path)
    if source_root() != candidate(base, data["commit"]):
        raise UpdateError("시작한 버전과 재실행 요청이 다릅니다.")
    _write(path.with_suffix(".ack"), {"nonce": data["nonce"], "commit": data["commit"], "pid": os.getpid()})


def run_handoff(path: Path, *, process_type=WindowsProcess, launch=_launch,
                clock=time.monotonic, sleep=time.sleep) -> None:
    data, base = _job(path)
    old = process_type(data["pid"], data["created"])
    try:
        _write(path.with_suffix(".ready"), {"nonce": data["nonce"]})
        while not path.with_suffix(".go").exists():
            if path.with_suffix(".cancel").exists():
                return
            if old.exited():
                return  # User closed the app before the idle restart was armed.
            sleep(0.2)
        deadline = clock() + 120
        while not old.exited():
            if clock() >= deadline:
                raise UpdateError("기존 앱이 종료되지 않아 재실행하지 않았습니다.")
            sleep(0.2)
    finally:
        old.close()
    # Prove the old instance released its lock; do not use acquire(), which raises another GUI.
    from PySide6.QtCore import QLockFile
    from .instance import default_lock_path
    lock = QLockFile(str(default_lock_path()))
    if not lock.tryLock(100):
        raise UpdateError("다른 앱 인스턴스가 있어 중복 재실행하지 않았습니다.")
    lock.unlock()
    root = candidate(base, data["commit"])
    previous = Path(data["previous_root"])

    def rollback():
        if not (previous / "src/yt_rec/app.py").is_file():
            raise UpdateError("이전 실행 경로를 찾지 못해 자동 복구하지 않았습니다.")
        launch(previous, no_check=True, **({"argv": data["argv"]} if data.get("argv") else {}))
        raise UpdateError("새 앱이 시작하지 못해 이전 버전으로 돌아갔습니다.")

    try:
        process = launch(root, job=path, **({"argv": data["argv"]} if data.get("argv") else {}))
    except OSError:
        rollback()
    deadline = clock() + 60
    while process.poll() is None:
        ack = path.with_suffix(".ack")
        if ack.exists():
            response = _json(ack)
            if response != {"nonce": data["nonce"], "commit": data["commit"], "pid": process.pid}:
                raise UpdateError("새 앱의 시작 확인이 일치하지 않습니다.")
            sleep(2)
            if process.poll() is None:
                _write(base / "active.json", {"commit": data["commit"]})
                _write(base / "last-result.json", {"ok": True, "commit": data["commit"]})
                return
            break
        if clock() >= deadline:
            raise UpdateError("새 앱이 실행 중이지만 시작 확인이 없어 자동 복구 실행을 보류했습니다.")
        sleep(0.2)
    if process.poll() == 0:
        raise UpdateError("새 앱이 정상 종료되어 자동 복구 실행을 하지 않았습니다.")
    # Definitely exited: no concurrent rollback instance. Keep the old active pointer.
    rollback()


if __name__ == "__main__":
    try:
        if len(sys.argv) != 2 or not supported():
            raise UpdateError("지원하지 않는 업데이트 실행 요청입니다.")
        run_handoff(Path(sys.argv[1]))
    except Exception as exc:
        message = str(exc) if isinstance(exc, UpdateError) else "업데이트 재실행에 실패했습니다."
        _write(update_directory() / "last-result.json", {"ok": False, "message": message})
        raise SystemExit(1)
