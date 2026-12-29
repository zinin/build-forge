from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import functools
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Iterator, Mapping, Sequence

from remote_run import worktree
from remote_run.timing import Timing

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

_FAKE_SSH_TEMPLATE = """\
#!/usr/bin/env python3
import os
import signal
import subprocess
import sys
import threading
import time

THERE_HOME = {there_home!r}
THERE_PATH = {there_path!r}
THERE_TMP = {there_tmp!r}
THERE_POWER = {there_power!r}
EXTRA_ENV = {extra_env!r}

_OPTS_WITH_ARG = set("BbcDEeFIiJLlmoOPpQRSWw")


def _parse_args(argv):
    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg == "--":
            idx += 1
            break
        if not arg.startswith("-") or arg == "-":
            break
        opt = arg[1:2]
        if opt in _OPTS_WITH_ARG:
            if len(arg) == 2:
                idx += 2
            else:
                idx += 1
        else:
            idx += 1
    if idx >= len(argv):
        return None, ""
    return argv[idx], " ".join(argv[idx + 1 :])


def _write_all(fd, data):
    view = memoryview(data)
    written = 0
    while written < len(view):
        n = os.write(fd, view[written:])
        if n <= 0:
            raise BrokenPipeError()
        written += n


def main():
    host, remote_cmd = _parse_args(sys.argv[1:])
    if not host:
        sys.stderr.write("ssh: missing destination\\n")
        sys.stderr.flush()
        sys.exit(255)

    hostname = host.split("@", 1)[-1]
    if hostname == "unreachable.example":
        sys.stderr.write(
            f"ssh: connect to host {{hostname}} port 22: Connection timed out\\n"
        )
        sys.stderr.flush()
        sys.exit(255)

    if hostname == "silent.example":
        def _die(signum, _frame):
            os._exit(128 + signum)

        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, _die)
        while True:
            time.sleep(60)

    remote_env = {{
        "HOME": THERE_HOME,
        "PATH": THERE_PATH,
        "LANG": "C.UTF-8",
        "TMPDIR": THERE_TMP,
        "USER": os.environ.get("USER", "test"),
        "LOGNAME": os.environ.get("LOGNAME", "test"),
        "SHELL": "/bin/sh",
        "GIT_CONFIG_NOSYSTEM": "1",
        "BUILD_FORGE_POWER_SUPPLY": THERE_POWER,
    }}
    remote_env.update(EXTRA_ENV)
    os.makedirs(THERE_TMP, exist_ok=True)
    child = subprocess.Popen(
        ["/bin/sh", "-c", remote_cmd],
        cwd=THERE_HOME,
        env=remote_env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    received_sig = [0]

    def _on_signal(signum, _frame):
        received_sig[0] = signum
        if child.poll() is None:
            try:
                child.terminate()
            except OSError:
                pass

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, _on_signal)

    def _pump_in():
        try:
            while True:
                chunk = os.read(0, 65536)
                if not chunk:
                    break
                _write_all(child.stdin.fileno(), chunk)
        except OSError:
            pass
        finally:
            try:
                child.stdin.close()
            except OSError:
                pass

    def _pump_stream(stream, target_fd):
        try:
            while True:
                chunk = os.read(stream.fileno(), 65536)
                if not chunk:
                    break
                _write_all(target_fd, chunk)
        except OSError:
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    t_in = threading.Thread(target=_pump_in, daemon=True)
    t_out = threading.Thread(target=_pump_stream, args=(child.stdout, 1), daemon=True)
    t_err = threading.Thread(target=_pump_stream, args=(child.stderr, 2), daemon=True)
    t_in.start()
    t_out.start()
    t_err.start()

    while True:
        try:
            rc = child.wait(timeout=0.5)
            break
        except subprocess.TimeoutExpired:
            if received_sig[0]:
                try:
                    child.kill()
                except OSError:
                    pass
                try:
                    rc = child.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    rc = -received_sig[0]
                break

    t_out.join(timeout=5.0)
    t_err.join(timeout=5.0)
    if rc < 0:
        sys.exit(128 + (-rc))
    if received_sig[0]:
        sys.exit(128 + received_sig[0])
    sys.exit(rc)


if __name__ == "__main__":
    main()
"""

_FAKE_SYSTEMD_RUN_TEMPLATE = """\
#!/usr/bin/env python3
import ctypes
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

UNITS_DIR = Path({units_dir!r})
ARGS_FILE = Path({args_file!r})

_PR_SET_CHILD_SUBREAPER = 36
_OPTS_WITH_ARG = {{
    "-u",
    "--unit",
    "-p",
    "--property",
    "-E",
    "--setenv",
    "--working-directory",
    "--description",
    "--slice",
    "--uid",
    "--gid",
}}


def _parse_args(argv):
    unit = None
    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg == "--":
            idx += 1
            break
        if not arg.startswith("-") or arg == "-":
            break
        if arg.startswith("--unit="):
            unit = arg.split("=", 1)[1]
            idx += 1
            continue
        if arg in ("-u", "--unit"):
            if idx + 1 < len(argv):
                unit = argv[idx + 1]
                idx += 2
            else:
                idx += 1
            continue
        if arg in _OPTS_WITH_ARG:
            idx += 2
            continue
        idx += 1
    return unit or f"run-{{os.getpid()}}", argv[idx:]


def _descendants(root_pid):
    children = {{}}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return []
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            raw = Path(f"/proc/{{pid}}/stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rparen = raw.rfind(")")
        if rparen < 0:
            continue
        fields = raw[rparen + 2 :].split()
        if len(fields) < 2:
            continue
        try:
            ppid = int(fields[1])
        except ValueError:
            continue
        children.setdefault(ppid, []).append(pid)

    found = []
    stack = list(children.get(root_pid, ()))
    seen = set()
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        found.append(pid)
        stack.extend(children.get(pid, ()))
    return found


def _reap_children():
    while True:
        try:
            pid, _status = os.waitpid(-1, os.WNOHANG)
            if pid == 0:
                return
        except ChildProcessError:
            return


def _kill_descendants(root_pid):
    for sig, wait_sec in ((signal.SIGTERM, 0.5), (signal.SIGKILL, 2.0)):
        deadline = time.monotonic() + wait_sec
        sent = set()
        while True:
            _reap_children()
            pids = _descendants(root_pid)
            if not pids:
                return
            for pid in pids:
                if pid not in sent or sig == signal.SIGKILL:
                    try:
                        os.kill(pid, sig)
                    except OSError:
                        pass
                    sent.add(pid)
            if time.monotonic() >= deadline:
                break
            time.sleep(0.02)
    _reap_children()


def main():
    ARGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(ARGS_FILE, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(sys.argv[1:]) + "\\n")

    unit, cmd = _parse_args(sys.argv[1:])
    if not cmd:
        sys.stderr.write("systemd-run: missing command\\n")
        sys.exit(2)

    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0)
    except OSError:
        pass

    UNITS_DIR.mkdir(parents=True, exist_ok=True)
    unit_file = UNITS_DIR / unit
    unit_file.write_text(str(os.getpid()), encoding="utf-8")

    child = None
    received_sig = [0]

    def _forward(signum, _frame):
        received_sig[0] = signum
        if child is not None and child.poll() is None:
            try:
                child.send_signal(signum)
            except OSError:
                pass

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, _forward)

    rc = 1
    try:
        child = subprocess.Popen(cmd)
        rc = child.wait()
    finally:
        _kill_descendants(os.getpid())
        try:
            unit_file.unlink()
        except FileNotFoundError:
            pass

    if rc < 0:
        sys.exit(128 + (-rc))
    if received_sig[0]:
        sys.exit(128 + received_sig[0])
    sys.exit(rc)


if __name__ == "__main__":
    main()
"""

_FAKE_SYSTEMCTL_TEMPLATE = """\
#!/usr/bin/env python3
import sys
from pathlib import Path

UNITS_DIR = Path({units_dir!r})
STATE_FILE = Path({state_file!r})


def main():
    args = sys.argv[1:]
    quiet = False
    pos = []
    for arg in args:
        if arg == "--user":
            continue
        if arg in ("-q", "--quiet"):
            quiet = True
            continue
        if arg.startswith("-"):
            continue
        pos.append(arg)

    if not pos:
        sys.exit(1)

    cmd = pos[0]
    if cmd == "is-system-running":
        state = "running"
        if STATE_FILE.exists():
            state = STATE_FILE.read_text(encoding="utf-8").strip() or "running"
        if not quiet:
            sys.stdout.write(state + "\\n")
            sys.stdout.flush()
        sys.exit(0 if state == "running" else 1)

    if cmd == "is-active" and len(pos) >= 2:
        unit = pos[1]
        active = (UNITS_DIR / unit).exists()
        if not quiet:
            sys.stdout.write(("active" if active else "inactive") + "\\n")
            sys.stdout.flush()
        sys.exit(0 if active else 3)

    sys.stderr.write(f"systemctl: unsupported command: {{' '.join(pos)}}\\n")
    sys.exit(1)


if __name__ == "__main__":
    main()
"""

_REAL_SYSTEMD_WRAPPER_TEMPLATE = """\
#!/usr/bin/env python3
import os
import sys

REAL_SYSTEMD_RUN = {real_systemd_run!r}
SETENVS = {setenvs!r}

cmd = [REAL_SYSTEMD_RUN]
for item in SETENVS:
    cmd.append(f"--setenv={{item}}")
cmd.extend(sys.argv[1:])
os.execv(REAL_SYSTEMD_RUN, cmd)
"""

_FAKE_CARGO_TEMPLATE = """\
#!/usr/bin/env python3
import os
import sys
from pathlib import Path

VERSION_FILE = Path({version_file!r})
NO_CLIPPY_FILE = Path({no_clippy_file!r})
CALLS_FILE = {calls_file!r}


def main():
    args = sys.argv[1:]
    rest = args[1:] if (args and args[0].startswith("+")) else args
    if len(rest) == 1 and rest[0] in ("-V", "--version"):
        version = "cargo 1.93.1"
        if VERSION_FILE.exists():
            version = VERSION_FILE.read_text(encoding="utf-8").strip()
        sys.stdout.write(version + "\\n")
        sys.stdout.flush()
        sys.exit(0)
    if len(rest) == 2 and rest[0] == "clippy" and rest[1] in ("-V", "--version"):
        if NO_CLIPPY_FILE.exists():
            sys.stderr.write("error: 'cargo-clippy' is not installed\\n")
            sys.stderr.flush()
            sys.exit(1)
        sys.stdout.write("clippy 0.1.93\\n")
        sys.stdout.flush()
        sys.exit(0)
    cwd = os.getcwd()
    if CALLS_FILE:
        with open(CALLS_FILE, "a", encoding="utf-8") as fh:
            fh.write(cwd + "\\n")
            fh.flush()
    sys.stdout.write(f"args: {{' '.join(args)}}\\n")
    sys.stdout.write(f"cwd: {{cwd}}\\n")
    sys.stdout.flush()
    sys.exit(0)


if __name__ == "__main__":
    main()
"""

_FAKE_JAVA_TEMPLATE = """\
#!/usr/bin/env python3
import sys
from pathlib import Path

VERSION_FILE = Path({version_file!r})


def main():
    args = sys.argv[1:]
    version = 'openjdk version "25.0.1"'
    if VERSION_FILE.exists():
        version = VERSION_FILE.read_text(encoding="utf-8").strip()
    if "--version" in args:
        sys.stdout.write(version + "\\n")
        sys.stdout.flush()
    else:
        sys.stderr.write(version + "\\n")
        sys.stderr.flush()
    sys.exit(0)


if __name__ == "__main__":
    main()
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


@functools.lru_cache(maxsize=1)
def user_systemd_works() -> bool:
    systemd_run = shutil.which("systemd-run")
    systemctl = shutil.which("systemctl")
    if not systemd_run or not systemctl:
        return False
    try:
        state_proc = subprocess.run(
            [systemctl, "--user", "is-system-running"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5,
            check=False,
        )
        state = state_proc.stdout.decode("utf-8", errors="replace").strip()
        if state not in ("running", "degraded"):
            return False
        probe = subprocess.run(
            [systemd_run, "--user", "--pipe", "--wait", "--collect", "--quiet", "--", "true"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5,
            check=False,
        )
        return probe.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def older_python() -> str | None:
    """Python 3.9 to 3.11, if this machine has one: the other side may run it, this side may not."""
    for minor in (9, 10, 11):
        found = shutil.which(f"python3.{minor}")
        if found:
            return found
    return None


class Sandbox:
    def __init__(self, *, real_systemd: bool = False) -> None:
        self._real_systemd = real_systemd
        self._tmp = tempfile.TemporaryDirectory(prefix="remote-run-test-")
        self.root = Path(self._tmp.name).resolve()
        self.here = self.root / "here"
        self.there = self.root / "there"
        self.repo = self.here / "repo"
        self.config_path = self.here / ".config" / "build-forge" / "remote.toml"
        self._remote_root = self.there / "cache"

        self._bin_dir = self.root / "bin"
        self._runs_dir = self.root / "runs"
        self._tmp_dir = self.root / "tmp"
        self._there_bin = self.there / "bin"
        self._there_units = self.there / "units"
        self._there_tmp = self.there / "tmp"
        self._there_power = self.there / "power_supply"
        for directory in (
            self.here,
            self.here / "bin",
            self.there,
            self._there_bin,
            self._there_units,
            self._there_tmp,
            self._there_power,
            self.repo,
            self._bin_dir,
            self._runs_dir,
            self._tmp_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

        self._calls_file = self.root / "calls"
        self._service_args_file = self.root / "service-args.jsonl"
        self._sleeper_path = self._bin_dir / "sleeper"
        self._holder_path = self._bin_dir / "hold_lock.py"
        self._runner_path = self._bin_dir / "run_cli.py"
        self._write_executable(self._sleeper_path, _SLEEPER_SCRIPT)
        self._write_executable(self._holder_path, _LOCK_HOLDER_SCRIPT)
        self._write_executable(self._runner_path, _RUN_CLI_SCRIPT)
        self._install_remote_fakes()

        self._run_counter = 0
        self._procs: list[subprocess.Popen[str]] = []
        self._run_files: dict[subprocess.Popen[str], tuple[Path | None, Path]] = {}
        self._default_lock = self.here / ".local" / "state" / "build-forge" / "slot.lock"
        self._lock = self._default_lock

        self._init_repo()

    def _write_executable(self, path: Path, text: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
        path.chmod(0o755)
        return path

    def _install_remote_fakes(self) -> None:
        there_path = _minimal_path((self._there_bin,))
        extra_env: dict[str, str] = {}
        if self._real_systemd:
            for key in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
                val = os.environ.get(key)
                if val:
                    extra_env[key] = val
        self._write_executable(
            self.here / "bin" / "ssh",
            _FAKE_SSH_TEMPLATE.format(
                there_home=str(self.there),
                there_path=there_path,
                there_tmp=str(self._there_tmp),
                there_power=str(self._there_power),
                extra_env=extra_env,
            ),
        )
        if self._real_systemd:
            real_systemd_run = shutil.which("systemd-run") or "/usr/bin/systemd-run"
            setenvs = [
                f"HOME={self.there}",
                f"PATH={there_path}",
                f"TMPDIR={self._there_tmp}",
                "GIT_CONFIG_NOSYSTEM=1",
                f"BUILD_FORGE_POWER_SUPPLY={self._there_power}",
            ]
            for key, val in extra_env.items():
                setenvs.append(f"{key}={val}")
            self._write_executable(
                self._there_bin / "systemd-run",
                _REAL_SYSTEMD_WRAPPER_TEMPLATE.format(
                    real_systemd_run=real_systemd_run,
                    setenvs=setenvs,
                ),
            )
        else:
            self._write_executable(
                self._there_bin / "systemd-run",
                _FAKE_SYSTEMD_RUN_TEMPLATE.format(
                    units_dir=str(self._there_units),
                    args_file=str(self._service_args_file),
                ),
            )
            self._write_executable(
                self._there_bin / "systemctl",
                _FAKE_SYSTEMCTL_TEMPLATE.format(
                    units_dir=str(self._there_units),
                    state_file=str(self.there / "systemd-state"),
                ),
            )
        self._write_executable(
            self._there_bin / "cargo",
            _FAKE_CARGO_TEMPLATE.format(
                version_file=str(self.there / "cargo-version"),
                no_clippy_file=str(self.there / "no-clippy"),
                calls_file=str(self._calls_file),
            ),
        )
        self._write_executable(
            self._there_bin / "java",
            _FAKE_JAVA_TEMPLATE.format(
                version_file=str(self.there / "java-version"),
            ),
        )
        self._write_executable(
            self.here / "bin" / "cargo",
            _FAKE_CARGO_TEMPLATE.format(
                version_file=str(self.here / "cargo-version"),
                no_clippy_file=str(self.here / "no-clippy"),
                calls_file="",
            ),
        )
        self._write_executable(
            self.here / "bin" / "java",
            _FAKE_JAVA_TEMPLATE.format(
                version_file=str(self.here / "java-version"),
            ),
        )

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

    @contextlib.contextmanager
    def path_env(self) -> Iterator[None]:
        updates = {
            "HOME": str(self.here),
            "PATH": _minimal_path((self.here / "bin",)),
        }
        saved = {key: os.environ.get(key) for key in updates}
        os.environ.update(updates)
        try:
            yield
        finally:
            for key, old in saved.items():
                if old is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old

    def use_python_there(self, python: str) -> Path:
        """Returns the file that appears once that Python has been started there."""
        used = self.there / "python-used"
        self._write_executable(
            self._there_bin / "python3",
            f"#!/bin/sh\n: > {shlex.quote(str(used))}\nexec {shlex.quote(python)} \"$@\"\n",
        )
        return used

    def service_args(self) -> list[str]:
        if not self._service_args_file.exists():
            return []
        lines = [
            line
            for line in self._service_args_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        if not lines:
            return []
        return list(json.loads(lines[-1]))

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

        if machine_cfgs:
            raw_root = machine_cfgs[0].get("root")
            if isinstance(raw_root, Path):
                self._remote_root = raw_root
            elif isinstance(raw_root, str) and raw_root:
                if raw_root.startswith("~/"):
                    self._remote_root = self.there / raw_root[2:].lstrip("/")
                else:
                    self._remote_root = Path(raw_root)

        raw_lock = local_cfg.get("lock")
        if isinstance(raw_lock, Path):
            self._lock = raw_lock
        elif isinstance(raw_lock, str) and raw_lock:
            if raw_lock.startswith("~/"):
                rest = raw_lock[2:].lstrip("/")
                self._lock = (self.here / rest) if rest else self._default_lock
            else:
                self._lock = Path(raw_lock)
        else:
            self._lock = self._default_lock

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
        stdout_pipe: bool = False,
        stderr_pipe: bool = False,
        wrapper: Sequence[str] = (),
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
                [*wrapper, sys.executable, str(self._runner_path), payload],
                cwd=self.repo if cwd is None else Path(cwd),
                env=child_env,
                stdin=in_fh,
                stdout=subprocess.PIPE if stdout_pipe else out_fh,
                stderr=subprocess.PIPE if stderr_pipe else err_fh,
                text=True,
            )
        self._procs.append(proc)
        self._run_files[proc] = (None if stdout_pipe else out_path, err_path)
        return proc

    def finish(self, p: subprocess.Popen[str], sec: float = 15) -> subprocess.CompletedProcess[str]:
        out_path, err_path = self._run_files[p]
        if out_path is None:
            if p.stdout is not None and not p.stdout.closed:
                stdout, _ = p.communicate(timeout=sec)
                stdout = stdout or ""
                code = p.returncode
            else:
                stdout = ""
                code = p.wait(timeout=sec)
        else:
            code = p.wait(timeout=sec)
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
        return self._lock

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

    def _pids_in_sandbox(self) -> list[int]:
        my_pid = os.getpid()
        marker = str(self.root).encode("utf-8")
        env_markers = (
            f"HOME={self.here}".encode("utf-8"),
            f"HOME={self.there}".encode("utf-8"),
            f"TMPDIR={self._tmp_dir}".encode("utf-8"),
            f"TMPDIR={self._there_tmp}".encode("utf-8"),
        )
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
            matched = False
            try:
                raw_cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
                if marker in raw_cmd:
                    matched = True
            except OSError:
                pass
            if not matched:
                try:
                    raw_env = Path(f"/proc/{pid}/environ").read_bytes()
                    env_entries = raw_env.split(b"\x00")
                    if any(em in env_entries for em in env_markers):
                        matched = True
                except OSError:
                    pass
            if matched:
                found.append(pid)
        found.sort()
        return found

    def _ssh_pids(self) -> list[int]:
        return self._pids_matching(
            str(self.here / "bin" / "ssh").encode("utf-8"), exact_arg=True
        )

    def cut(self) -> None:
        for pid in self._ssh_pids():
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    def freeze(self) -> None:
        for pid in self._ssh_pids():
            try:
                os.kill(pid, signal.SIGSTOP)
            except OSError:
                pass

    def tree(self) -> Path:
        wt = worktree.find(self.repo)
        assert wt is not None
        repo_slug, tree_slug = worktree.names(wt)
        return self._remote_root / repo_slug / "trees" / tree_slug

    def sleepers(self) -> list[int]:
        return self._pids_matching(str(self._sleeper_path).encode("utf-8"), exact_arg=True)

    def close(self) -> None:
        self.cut()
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

        for pid in self._pids_in_sandbox():
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        end = time.monotonic() + 2.0
        while self._pids_in_sandbox() and time.monotonic() < end:
            time.sleep(0.02)

        self._tmp.cleanup()

    def __enter__(self) -> Sandbox:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
