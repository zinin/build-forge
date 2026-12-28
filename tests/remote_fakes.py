from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Iterator, Mapping, Sequence

from remote_run.timing import Timing

try:
    import tomllib
except ImportError:
    tomllib = None  # type: ignore[assignment]

REPO_ROOT = Path(__file__).resolve().parent.parent

FAST = Timing(probe=2, heartbeat=0.2, silence=1.5, transfer=20, stop_wait=3)

_EMPTY_ENV: Mapping[str, str] = MappingProxyType({})
_EMPTY_CONFIG: Mapping[str, object] = MappingProxyType({})


def _toml_key(key: str) -> str:
    if key and all(ch.isalnum() or ch in ("_", "-") for ch in key):
        return key
    return json.dumps(key)


def _toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, Path):
        return json.dumps(str(value))
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, Mapping):
        items = ", ".join(f"{_toml_key(str(k))} = {_toml_value(v)}" for k, v in value.items())
        return "{" + items + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    raise TypeError(f"unsupported TOML value: {value!r}")


def _toml_table(header: str, data: Mapping[str, object]) -> list[str]:
    lines = [header]
    for key, value in data.items():
        lines.append(f"{_toml_key(str(key))} = {_toml_value(value)}")
    lines.append("")
    return lines

_SLEEPER_SCRIPT = """\
#!/usr/bin/env python3
import sys
import time

duration = float(sys.argv[1]) if len(sys.argv) > 1 else 60.0
exit_code = int(sys.argv[2]) if len(sys.argv) > 2 else 0
deadline = time.monotonic() + duration
while True:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        break
    try:
        sys.stdout.write("tick\\n")
        sys.stdout.flush()
    except BrokenPipeError:
        pass
    time.sleep(min(0.2, remaining))
sys.exit(exit_code)
"""

_LOCK_HOLDER_SCRIPT = """\
#!/usr/bin/env python3
import fcntl
import os
import signal
import sys
import time

path = sys.argv[1]
parent = os.path.dirname(path)
if parent:
    os.makedirs(parent, mode=0o700, exist_ok=True)
fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)

deadline = time.monotonic() + 5.0
while True:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        break
    except BlockingIOError:
        if time.monotonic() >= deadline:
            os.close(fd)
            sys.stderr.write(f"timed out locking {path}\\n")
            sys.exit(1)
        time.sleep(0.02)

sys.stdout.write("locked\\n")
sys.stdout.flush()


def _stop(_signum, _frame):
    sys.exit(0)


signal.signal(signal.SIGTERM, _stop)
signal.signal(signal.SIGINT, _stop)

try:
    sys.stdin.read()
except KeyboardInterrupt:
    pass
finally:
    os.close(fd)
"""

_RUN_CLI_SCRIPT = """\
#!/usr/bin/env python3
import json
import sys

from remote_run.cli import main
from remote_run.timing import Timing

payload = json.loads(sys.argv[1])
timing = Timing(**payload["timing"])
argv = payload["argv"]
sys.exit(main(argv, timing=timing))
"""

_GRADLEW_TEMPLATE = """\
#!/usr/bin/env python3
import os
import subprocess
import sys
from pathlib import Path

CALLS_FILE = {calls_file!r}
SLEEPER = {sleeper!r}

root = Path(__file__).resolve().parent
cwd = os.getcwd()

sys.stdout.write(f"args: {{' '.join(sys.argv[1:])}}\\n")
sys.stdout.write(f"cwd: {{cwd}}\\n")
if (root / "print-env").exists():
    for key, value in sorted(os.environ.items()):
        sys.stdout.write(f"{{key}}={{value}}\\n")
sys.stdout.flush()

sys.stderr.write("note\\n")
sys.stderr.flush()

marker = root / "marker"
if marker.exists():
    data = marker.read_bytes()
    for rel in ("build/reports/tests/index.html", "build/test-results/test/TEST-a.xml"):
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)

if (root / "orphan").exists():
    subprocess.Popen(
        [sys.executable, SLEEPER, "60"],
        stdin=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )

with open(CALLS_FILE, "a", encoding="utf-8") as fh:
    fh.write(cwd + "\\n")
    fh.flush()

exit_code = 0
exit_file = root / "exit-code"
if exit_file.exists():
    raw = exit_file.read_text(encoding="utf-8").strip()
    if raw:
        exit_code = int(raw)

slow_file = root / "slow"
if slow_file.exists():
    duration = slow_file.read_text(encoding="utf-8").strip() or "1"
    os.execv(sys.executable, [sys.executable, SLEEPER, duration, str(exit_code)])

sys.exit(exit_code)
"""


def _minimal_path(extra: tuple[Path, ...] = ()) -> str:
    parts: list[str] = []
    for entry in extra:
        text = str(entry)
        if text not in parts:
            parts.append(text)
    for candidate in (
        Path(sys.executable).resolve().parent,
        Path(shutil.which("git") or "/usr/bin/git").resolve().parent,
        Path("/usr/local/bin"),
        Path("/usr/bin"),
        Path("/bin"),
    ):
        text = str(candidate)
        if text not in parts:
            parts.append(text)
    return os.pathsep.join(parts)


class Sandbox:
    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="remote-run-test-")
        self.root = Path(self._tmp.name).resolve()
        self.here = self.root / "here"
        self.there = self.root / "there"
        self.repo = self.here / "repo"
        self.config_path = self.here / ".config" / "build-forge" / "remote.toml"

        self._bin_dir = self.root / "bin"
        self._runs_dir = self.root / "runs"
        self._tmp_dir = self.root / "tmp"
        for directory in (self.here, self.there, self.repo, self._bin_dir, self._runs_dir, self._tmp_dir):
            directory.mkdir(parents=True, exist_ok=True)

        self._calls_file = self.root / "calls"
        self._sleeper_path = self._bin_dir / "sleeper"
        self._holder_path = self._bin_dir / "hold_lock.py"
        self._runner_path = self._bin_dir / "run_cli.py"
        self._write_executable(self._sleeper_path, _SLEEPER_SCRIPT)
        self._write_executable(self._holder_path, _LOCK_HOLDER_SCRIPT)
        self._write_executable(self._runner_path, _RUN_CLI_SCRIPT)

        self._run_counter = 0
        self._procs: list[subprocess.Popen[str]] = []
        self._run_files: dict[subprocess.Popen[str], tuple[Path, Path]] = {}

        self._init_repo()

    def _write_executable(self, path: Path, text: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
        path.chmod(0o755)
        return path

    def _init_repo(self) -> None:
        self.git("init", "-q", cwd=self.repo)
        self.git("config", "user.name", "Test", cwd=self.repo)
        self.git("config", "user.email", "test@example.com", cwd=self.repo)
        self.git("config", "commit.gpgsign", "false", cwd=self.repo)
        self.write(".gitignore", "build/\n")
        gradlew = _GRADLEW_TEMPLATE.format(
            calls_file=str(self._calls_file),
            sleeper=str(self._sleeper_path),
        )
        self._write_executable(self.repo / "gradlew", gradlew)
        self.git("add", ".gitignore", "gradlew", cwd=self.repo)
        self.git("commit", "-qm", "initial", cwd=self.repo)
        self.git("tag", "v1", cwd=self.repo)

    def _base_env(self) -> dict[str, str]:
        return {
            "HOME": str(self.here),
            "PATH": _minimal_path((self.here / "bin",)),
            "PYTHONPATH": str(REPO_ROOT),
            "LANG": "C.UTF-8",
            "TMPDIR": str(self._tmp_dir),
        }

    def write(self, name: str, text: str | bytes) -> Path:
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        data = text if isinstance(text, bytes) else text.encode("utf-8")
        path.write_bytes(data)
        return path

    def config(
        self,
        *,
        local: Mapping[str, object] = _EMPTY_CONFIG,
        machine: Mapping[str, object] = _EMPTY_CONFIG,
        repo: Mapping[str, object] = _EMPTY_CONFIG,
        machines: Sequence[Mapping[str, object]] | None = None,
    ) -> None:
        local_cfg: dict[str, object] = {"max_load": 1000}
        local_cfg.update(local)

        base_machine: dict[str, object] = {
            "name": "laptop",
            "ssh": "laptop.example",
            "root": str(self.there / "cache"),
            "max_load": 1000,
        }
        if machines is not None:
            machine_cfgs = [{**base_machine, **entry} for entry in machines]
        else:
            machine_cfgs = [{**base_machine, **machine}]

        repo_cfg: dict[str, object] = {
            "path": str(self.repo),
            "gradle": ["build", "check", "test", "integrationTest"],
            "gradle_with": ["checkLicense", "ktlintCheck"],
            "cargo": ["test", "clippy"],
            "local_if": [r"-P\w+Write=true"],
            "reports": ["**/build/reports", "**/build/test-results"],
            "keep": ["build", ".gradle", ".kotlin", "target"],
            "pass_env": [],
        }
        repo_cfg.update(repo)

        lines: list[str] = []
        lines.extend(_toml_table("[local]", local_cfg))
        for entry in machine_cfgs:
            lines.extend(_toml_table("[[machine]]", entry))
        lines.extend(_toml_table("[[repo]]", repo_cfg))

        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text("\n".join(lines), encoding="utf-8")

    def git(self, *args: str, cwd: Path | None = None) -> str:
        env = self._base_env()
        env.update(
            {
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            }
        )
        proc = subprocess.run(
            ["git", *args],
            cwd=self.repo if cwd is None else Path(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"git {' '.join(args)} failed ({proc.returncode}): {err}")
        return proc.stdout.decode("utf-8", errors="replace")

    def start(
        self,
        *args: str,
        cwd: Path | None = None,
        env: Mapping[str, str] = _EMPTY_ENV,
        stdin: str = "",
        timing: Timing = FAST,
    ) -> subprocess.Popen[str]:
        self._run_counter += 1
        prefix = self._runs_dir / f"run-{self._run_counter}"
        in_path = prefix.with_suffix(".in")
        out_path = prefix.with_suffix(".out")
        err_path = prefix.with_suffix(".err")
        in_path.write_bytes(stdin.encode("utf-8"))

        child_env = self._base_env()
        child_env.update(env)

        payload = json.dumps({"argv": list(args), "timing": dataclasses.asdict(timing)})
        with open(in_path, "rb") as in_fh, open(out_path, "wb") as out_fh, open(err_path, "wb") as err_fh:
            proc = subprocess.Popen(
                [sys.executable, str(self._runner_path), payload],
                cwd=self.repo if cwd is None else Path(cwd),
                env=child_env,
                stdin=in_fh,
                stdout=out_fh,
                stderr=err_fh,
                text=True,
            )
        self._procs.append(proc)
        self._run_files[proc] = (out_path, err_path)
        return proc

    def finish(self, p: subprocess.Popen[str], sec: float = 15) -> subprocess.CompletedProcess[str]:
        code = p.wait(timeout=sec)
        out_path, err_path = self._run_files[p]
        stdout = out_path.read_text(encoding="utf-8", errors="replace")
        stderr = err_path.read_text(encoding="utf-8", errors="replace")
        return subprocess.CompletedProcess(p.args, code, stdout, stderr)

    def run(
        self,
        *args: str,
        cwd: Path | None = None,
        env: Mapping[str, str] = _EMPTY_ENV,
        stdin: str = "",
        timing: Timing = FAST,
    ) -> subprocess.CompletedProcess[str]:
        proc = self.start(*args, cwd=cwd, env=env, stdin=stdin, timing=timing)
        return self.finish(proc)

    def wait_for(self, check: Callable[[], object], sec: float = 10) -> None:
        deadline = time.monotonic() + sec
        while True:
            if check():
                return
            if time.monotonic() >= deadline:
                raise AssertionError(f"condition not met within {sec}s")
            time.sleep(0.02)

    def calls(self) -> list[str]:
        if not self._calls_file.exists():
            return []
        return [line for line in self._calls_file.read_text(encoding="utf-8").splitlines() if line]

    def started(self) -> bool:
        return bool(self.calls())

    def _lock_path(self) -> Path:
        default = self.here / ".local" / "state" / "build-forge" / "slot.lock"
        if tomllib is None or not self.config_path.is_file():
            return default
        try:
            data = tomllib.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            return default
        local = data.get("local")
        if not isinstance(local, dict):
            return default
        raw = local.get("lock")
        if not isinstance(raw, str) or not raw:
            return default
        if raw.startswith("~/"):
            return self.here / raw[2:]
        return Path(raw)

    def slot_taken(self) -> bool:
        path = self._lock_path()
        try:
            fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
        except FileNotFoundError:
            return False
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        finally:
            os.close(fd)

    @contextlib.contextmanager
    def busy_here(self) -> Iterator[None]:
        path = self._lock_path()
        proc = subprocess.Popen(
            [sys.executable, str(self._holder_path), str(path)],
            cwd=self.root,
            env=self._base_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self._procs.append(proc)
        try:
            assert proc.stdout is not None
            ready = proc.stdout.readline().strip()
            if ready != "locked":
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=1.0)
                err = proc.stderr.read() if proc.stderr is not None else ""
                raise RuntimeError(f"busy_here failed to acquire {path}: {ready!r} {err!r}")
            yield
        finally:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            if proc.poll() is None:
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    try:
                        proc.terminate()
                        proc.wait(timeout=2.0)
                    except (OSError, subprocess.TimeoutExpired):
                        try:
                            proc.kill()
                            proc.wait(timeout=1.0)
                        except OSError:
                            pass
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            if proc in self._procs:
                self._procs.remove(proc)

    def _pids_matching(self, needle: bytes, *, exact_arg: bool = False) -> list[int]:
        my_pid = os.getpid()
        found: list[int] = []
        try:
            entries = os.listdir("/proc")
        except OSError:
            return []
        for entry in entries:
            if not entry.isdigit():
                continue
            pid = int(entry)
            if pid == my_pid:
                continue
            try:
                raw = Path(f"/proc/{pid}/cmdline").read_bytes()
            except OSError:
                continue
            if not raw:
                continue
            if exact_arg:
                if needle in raw.split(b"\x00"):
                    found.append(pid)
            else:
                if needle in raw:
                    found.append(pid)
        found.sort()
        return found

    def sleepers(self) -> list[int]:
        return self._pids_matching(str(self._sleeper_path).encode("utf-8"), exact_arg=True)

    def close(self) -> None:
        for proc in self._procs:
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
        deadline = time.monotonic() + 2.0
        for proc in self._procs:
            remaining = max(0.0, deadline - time.monotonic())
            if proc.poll() is None:
                try:
                    proc.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                        proc.wait(timeout=1.0)
                    except OSError:
                        pass
        self._procs.clear()

        marker = str(self.root).encode("utf-8")
        for pid in self._pids_matching(marker):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        end = time.monotonic() + 2.0
        while self._pids_matching(marker) and time.monotonic() < end:
            time.sleep(0.02)

        self._tmp.cleanup()

    def __enter__(self) -> Sandbox:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
