from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence


@dataclass(frozen=True)
class Command:
    tool: str
    argv: tuple[str, ...]
    program: str


class Refused(Exception):
    pass


def resolve(argv: Sequence[str], cwd: Path, root: Path) -> Command:
    args = tuple(argv)
    if not args or not args[0]:
        raise Refused("no command given")

    prog = args[0]
    if prog in ("gradle", "cargo"):
        return Command(tool=prog, argv=args, program=prog)

    if os.sep not in prog or os.path.basename(prog) != "gradlew":
        raise Refused(f"command {prog!r} is not an allowed build tool")

    try:
        real_root = root.resolve()
        real_prog = (cwd / prog).resolve()
        if not real_prog.is_relative_to(real_root):
            raise Refused(f"{prog!r} resolves outside {real_root}")
        is_file = real_prog.is_file()
    except (OSError, RuntimeError, ValueError) as exc:
        raise Refused(f"cannot resolve {prog!r}: {exc}") from exc

    if not is_file:
        raise Refused(f"{prog!r} is not an existing file")

    rel = real_prog.relative_to(real_root).as_posix()
    return Command(tool="gradle", argv=args, program=rel)
