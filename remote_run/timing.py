from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Timing:
    probe: float = 5.0
    heartbeat: float = 10.0
    silence: float = 60.0
    transfer: float = 300.0
    stop_wait: float = 15.0
    notice: float = 300.0
