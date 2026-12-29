from __future__ import annotations

import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Sequence

from remote_run.timing import Timing

# These cancel a run. Under nohup SIGHUP is not one of them: it is ignored, so that the run outlives the terminal
CANCEL_SIGNALS = tuple(
    sig
    for name in ("SIGINT", "SIGTERM", "SIGHUP")
    if (sig := getattr(signal, name, None)) is not None
    and not (name == "SIGHUP" and signal.getsignal(sig) is signal.SIG_IGN)
)


def run(
    argv: Sequence[str],
    cwd: Path,
    *,
    timing: Timing,
    say: Callable[[str], None],
) -> int:
    if not argv:
        say("no command given")
        return 2

    received: list[int] = []
    pending: list[int] = []
    proc: subprocess.Popen[bytes] | None = None
    previous_handlers: dict[int, Any] = {}
    is_main = threading.current_thread() is threading.main_thread()

    def _forward(signum: int) -> None:
        if proc is not None and proc.poll() is None:
            try:
                proc.send_signal(signum)
            except OSError:
                pass

    def _handle(signum: int, _frame: Any) -> None:
        received.append(signum)
        if proc is None:
            pending.append(signum)
        else:
            _forward(signum)

    stop_event = threading.Event()
    ticker: threading.Thread | None = None

    try:
        if is_main:
            for sig in CANCEL_SIGNALS:
                previous_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _handle)

        if received:
            return 128 + received[-1]

        start = time.monotonic()
        try:
            proc = subprocess.Popen(list(argv), cwd=cwd)
        except FileNotFoundError:
            say(f"{argv[0]}: command not found")
            return 127
        except OSError as exc:
            say(f"{argv[0]}: {exc.strerror or exc}")
            return 126

        while pending:
            _forward(pending.pop(0))

        if timing.notice > 0:

            def _notice_loop() -> None:
                while not stop_event.wait(timing.notice):
                    minutes = round((time.monotonic() - start) / 60)
                    say(f"still running here ({minutes} min)")

            ticker = threading.Thread(target=_notice_loop, daemon=True)
            ticker.start()

        rc = proc.wait()
        if rc < 0:
            return 128 + (-rc)
        if received:
            return 128 + received[-1]
        return rc
    finally:
        stop_event.set()
        if ticker is not None:
            ticker.join()
        if is_main:
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)
