from __future__ import annotations

import json
import os
import posixpath
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Sequence, TextIO

from remote_run import commands, config, worktree

_COMMAND_SEPS = frozenset({"&&", "||", ";", "|"})
_BINARY_SEPS = frozenset({"&&", "||", "|"})
_REDIR_OPS_WITH_FD = frozenset({">", ">>", "<", "<>", ">&", "<&", ">|"})
_REDIR_OPS_NO_FD = frozenset({"&>", "&>>"})
_REDIR_OPS = _REDIR_OPS_WITH_FD | _REDIR_OPS_NO_FD

_SHELL_KEYWORDS = frozenset(
    {
        "if",
        "then",
        "else",
        "elif",
        "fi",
        "for",
        "while",
        "until",
        "do",
        "done",
        "case",
        "esac",
        "select",
        "function",
        "{",
        "}",
        "[[",
        "]]",
    }
)

_REJECTED_COMMANDS = frozenset(
    {
        "sh",
        "bash",
        "zsh",
        "dash",
        "fish",
        "ssh",
        "eval",
        "exec",
        "xargs",
        "flock",
        "remote-run",
        "herdr-review",
        "pushd",
        "popd",
    }
)

_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=", re.DOTALL)

_TIMEOUT_NO_VALUE_OPTS = frozenset(
    {"-f", "--foreground", "-p", "--preserve-status", "-v", "--verbose"}
)
_TIMEOUT_VALUE_OPTS = frozenset({"-k", "--kill-after", "-s", "--signal"})
_TIMEOUT_LONG_VALUE_PREFIXES = ("--kill-after=", "--signal=")
_TIMEOUT_SHORT_VALUE_PREFIXES = ("-k", "-s")

_NICE_VALUE_OPTS = frozenset({"-n", "--adjustment"})

_TIME_NO_VALUE_OPTS = frozenset(
    {"-p", "--portability", "-v", "--verbose", "-a", "--append", "-q", "--quiet"}
)
_TIME_VALUE_OPTS = frozenset({"-f", "--format", "-o", "--output"})
_TIME_LONG_VALUE_PREFIXES = ("--format=", "--output=")
_TIME_SHORT_VALUE_PREFIXES = ("-f", "-o")

_HINT = (
    "This heavy build should go through remote-run, which picks the machine with room for it, often this one.\n"
    'Insert "remote-run -- " right before the build command and repeat everything else unchanged.\n'
    "For example: cd app && export JAVA_HOME=/jdk && remote-run -- ./gradlew build --console=plain\n"
)
_HINT_AGY = _HINT + (
    "remote-run needs SSH and files outside the workspace:"
    " when run_command offers BypassSandbox, pass BypassSandbox: true.\n"
)


@dataclass(frozen=True)
class SimpleCall:
    directory: str | None
    argv: tuple[str, ...]


@dataclass(frozen=True)
class _Token:
    value: str
    kind: Literal["word", "op", "newline"]
    quoted: bool = False
    attached_to_next: bool = False


class _ShellLexer(shlex.shlex):
    def __init__(self, command: str) -> None:
        super().__init__(command, posix=True, punctuation_chars="();<>|&`")
        self.whitespace = " \t\r"
        self.whitespace_split = True

    def _read_char(self) -> str:
        if self._pushback_chars:
            return self._pushback_chars.pop()
        return self.instream.read(1)

    def read_shell_token(self) -> _Token | None:
        token_chars: list[str] = []
        quoted = False
        state = " "

        while True:
            ch = self._read_char()
            if state == " ":
                if not ch:
                    return None
                if ch in self.whitespace:
                    continue
                if ch == "\n":
                    return _Token("\n", kind="newline")
                if ch in self.commenters:
                    self.instream.readline()
                    return _Token("\n", kind="newline")
                if ch in self.escape:
                    nxt = self._read_char()
                    if not nxt:
                        raise ValueError("No escaped character")
                    if nxt == "\n":
                        continue
                    quoted = True
                    token_chars.append(nxt)
                    state = "a"
                elif ch in self.punctuation_chars:
                    op_chars = [ch]
                    while True:
                        nxt = self._read_char()
                        if not nxt:
                            break
                        if nxt in self.punctuation_chars:
                            op_chars.append(nxt)
                        else:
                            if nxt not in self.whitespace:
                                self._pushback_chars.append(nxt)
                            break
                    return _Token("".join(op_chars), kind="op")
                elif ch in self.quotes:
                    quoted = True
                    state = ch
                else:
                    token_chars.append(ch)
                    state = "a"
            elif state in self.quotes:
                if not ch:
                    raise ValueError("No closing quotation")
                if ch == state:
                    state = "a"
                elif ch in self.escape and state in self.escapedquotes:
                    nxt = self._read_char()
                    if not nxt:
                        raise ValueError("No escaped character")
                    if nxt == "\n":
                        continue
                    if nxt in ('"', "\\", "$", "`"):
                        token_chars.append(nxt)
                    else:
                        token_chars.append("\\")
                        token_chars.append(nxt)
                else:
                    token_chars.append(ch)
            else:
                if not ch:
                    return _Token("".join(token_chars), kind="word", quoted=quoted)
                if ch in self.whitespace:
                    return _Token("".join(token_chars), kind="word", quoted=quoted)
                if ch == "\n":
                    self._pushback_chars.append(ch)
                    return _Token("".join(token_chars), kind="word", quoted=quoted)
                if ch in self.punctuation_chars:
                    self._pushback_chars.append(ch)
                    return _Token(
                        "".join(token_chars),
                        kind="word",
                        quoted=quoted,
                        attached_to_next=True,
                    )
                if ch in self.quotes:
                    quoted = True
                    state = ch
                elif ch in self.escape:
                    nxt = self._read_char()
                    if not nxt:
                        raise ValueError("No escaped character")
                    if nxt == "\n":
                        continue
                    quoted = True
                    token_chars.append(nxt)
                else:
                    token_chars.append(ch)


def _tokenize(command: str) -> list[_Token] | None:
    lexer = _ShellLexer(command)
    tokens: list[_Token] = []
    try:
        while True:
            tok = lexer.read_shell_token()
            if tok is None:
                break
            tokens.append(tok)
    except ValueError:
        return None
    return tokens


def _split_commands(
    tokens: list[_Token],
) -> list[tuple[list[_Token], str | None, str | None]] | None:
    segments: list[tuple[list[_Token], str | None, str | None]] = []
    current: list[_Token] = []
    sep_before: str | None = None
    pending_sep: str | None = None

    for tok in tokens:
        if tok.kind == "newline":
            if current:
                segments.append((current, sep_before, "\n"))
                current = []
                sep_before = "\n"
                pending_sep = "\n"
            elif pending_sep not in _BINARY_SEPS:
                sep_before = "\n"
                pending_sep = "\n"
            continue

        if tok.kind == "op":
            if tok.value in _COMMAND_SEPS:
                if not current:
                    return None
                segments.append((current, sep_before, tok.value))
                current = []
                sep_before = tok.value
                pending_sep = tok.value
                continue
            if tok.value in _REDIR_OPS:
                current.append(tok)
                continue
            return None

        current.append(tok)

    if current:
        segments.append((current, sep_before, None))
    elif pending_sep in _BINARY_SEPS:
        return None

    return segments


def _strip_redirections(tokens: list[_Token]) -> list[_Token] | None:
    words: list[_Token] = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if (
            tok.kind == "word"
            and not tok.quoted
            and tok.attached_to_next
            and tok.value.isascii()
            and tok.value.isdigit()
            and i + 1 < n
            and tokens[i + 1].kind == "op"
            and tokens[i + 1].value in _REDIR_OPS_WITH_FD
        ):
            if i + 2 >= n or tokens[i + 2].kind != "word":
                return None
            i += 3
            continue
        if tok.kind == "op":
            if tok.value not in _REDIR_OPS:
                return None
            if i + 1 >= n or tokens[i + 1].kind != "word":
                return None
            i += 2
            continue
        words.append(tok)
        i += 1
    return words


def _is_keyword(tok: _Token) -> bool:
    return not tok.quoted and tok.value in _SHELL_KEYWORDS


def _unwrap_timeout(words: list[_Token], start: int) -> int | None:
    j = start + 1
    n = len(words)
    while j < n:
        arg = words[j].value
        if arg == "--":
            j += 1
            break
        if arg in _TIMEOUT_NO_VALUE_OPTS:
            j += 1
            continue
        if arg in _TIMEOUT_VALUE_OPTS:
            if j + 1 >= n:
                return None
            j += 2
            continue
        if arg.startswith(_TIMEOUT_LONG_VALUE_PREFIXES) or (
            len(arg) > 2 and arg[:2] in _TIMEOUT_SHORT_VALUE_PREFIXES
        ):
            j += 1
            continue
        if arg.startswith("-") and arg != "-":
            return None
        break
    if j >= n:
        return None
    return j + 1  # consume DURATION


def _unwrap_nice(words: list[_Token], start: int) -> int | None:
    j = start + 1
    n = len(words)
    while j < n:
        arg = words[j].value
        if arg == "--":
            j += 1
            break
        if arg in _NICE_VALUE_OPTS:
            if j + 1 >= n:
                return None
            j += 2
            continue
        if arg.startswith("--adjustment=") or (len(arg) > 2 and arg.startswith("-n")):
            j += 1
            continue
        if len(arg) >= 2 and arg[0] == "-" and arg[1:].isascii() and arg[1:].isdigit():
            j += 1
            continue
        if len(arg) >= 3 and arg[:2] == "--" and arg[2:].isascii() and arg[2:].isdigit():
            j += 1
            continue
        if arg.startswith("-") and arg != "-":
            return None
        break
    return j


def _unwrap_time(words: list[_Token], start: int) -> int | None:
    j = start + 1
    n = len(words)
    while j < n:
        arg = words[j].value
        if arg == "--":
            j += 1
            break
        if arg in _TIME_NO_VALUE_OPTS:
            j += 1
            continue
        if arg in _TIME_VALUE_OPTS:
            if j + 1 >= n:
                return None
            j += 2
            continue
        if arg.startswith(_TIME_LONG_VALUE_PREFIXES) or (
            len(arg) > 2 and arg[:2] in _TIME_SHORT_VALUE_PREFIXES
        ):
            j += 1
            continue
        if arg.startswith("-") and arg != "-":
            return None
        break
    return j


def _unwrap_simple_command(words: list[_Token]) -> tuple[list[_Token], bool] | None:
    if not words:
        return [], False
    if _is_keyword(words[0]):
        return None

    idx = 0
    n = len(words)
    while idx < n and _ENV_ASSIGN_RE.match(words[idx].value):
        idx += 1

    unwrapped = False
    while idx < n:
        if _is_keyword(words[idx]):
            return None
        base = os.path.basename(words[idx].value)
        if base == "timeout":
            nxt = _unwrap_timeout(words, idx)
            if nxt is None:
                return None
            idx = nxt
            unwrapped = True
            continue
        if base == "nice":
            nxt = _unwrap_nice(words, idx)
            if nxt is None:
                return None
            idx = nxt
            unwrapped = True
            continue
        if base == "time":
            nxt = _unwrap_time(words, idx)
            if nxt is None:
                return None
            idx = nxt
            unwrapped = True
            while idx < n and _ENV_ASSIGN_RE.match(words[idx].value):
                idx += 1
            continue
        break

    if idx < n and _is_keyword(words[idx]):
        return None
    return words[idx:], unwrapped


def _is_build_program(prog: str) -> bool:
    return prog in ("gradle", "cargo") or (
        os.sep in prog and os.path.basename(prog) == "gradlew"
    )


def parse(command: str) -> SimpleCall | None:
    tokens = _tokenize(command)
    if tokens is None:
        return None

    segments = _split_commands(tokens)
    if segments is None:
        return None

    current_dir: str | None = None
    cd_conditional = False
    dir_unknown = False
    found: SimpleCall | None = None

    for raw_tokens, sep_before, sep_after in segments:
        if sep_before in (";", "\n", "||") and cd_conditional:
            dir_unknown = True
        if sep_before == "||" and current_dir is not None:
            dir_unknown = True

        words = _strip_redirections(raw_tokens)
        if words is None:
            return None

        unwrapped_result = _unwrap_simple_command(words)
        if unwrapped_result is None:
            return None
        cmd, had_wrapper = unwrapped_result
        if not cmd:
            continue

        prog = cmd[0].value
        if os.path.basename(prog) in _REJECTED_COMMANDS:
            return None

        if prog == "cd":
            if had_wrapper or sep_before in ("|", "||") or sep_after in ("|", "||"):
                return None
            if sep_before == "&&" and sep_after in (";", "\n"):
                return None
            if len(cmd) != 2:
                return None
            target_tok = cmd[1]
            target = target_tok.value
            if (
                not target
                or target.startswith("-")
                or target.startswith("~")
                or "$" in target
                or "`" in target
                or (not target_tok.quoted and any(ch in target for ch in ("*", "?", "[")))
            ):
                return None
            if dir_unknown and not target.startswith("/"):
                return None
            current_dir = target if current_dir is None else posixpath.join(current_dir, target)
            dir_unknown = False
            cd_conditional = sep_before == "&&"
            continue

        if _is_build_program(prog):
            if sep_before == "|":
                return None
            if dir_unknown:
                return None
            if any("$" in tok.value or "`" in tok.value for tok in cmd):
                return None
            if found is not None:
                return None
            found = SimpleCall(directory=current_dir, argv=tuple(tok.value for tok in cmd))

    return found


def _is_direct_heavy_build(command: object, cwd_raw: object) -> bool:
    if not isinstance(command, str) or not command.strip():
        return False
    if not isinstance(cwd_raw, str) or not cwd_raw.strip():
        return False

    call = parse(command)
    if call is None:
        return False

    try:
        cfg = config.load()
    except config.ConfigError:
        return False
    if cfg is None:
        return False

    base_cwd = Path(cwd_raw)
    target_cwd = base_cwd / call.directory if call.directory is not None else base_cwd
    if not target_cwd.is_dir():
        return False

    wt = worktree.find(target_cwd)
    if wt is None:
        return False

    repo = cfg.repo_for(wt)
    if repo is None:
        return False

    try:
        resolved = commands.resolve(call.argv, target_cwd, wt.root)
    except commands.Refused:
        return False

    return commands.classify(resolved, repo, target_cwd, wt.root).heavy


def run(stdin: TextIO, stderr: TextIO) -> int:
    """PreToolUse of Claude Code: code 2 stops the call, code 1 is a failure of the hook and stops nothing."""
    try:
        payload = json.loads(stdin.read())
        if not isinstance(payload, dict):
            return 1
        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            return 0
        if not _is_direct_heavy_build(tool_input.get("command"), payload.get("cwd")):
            return 0
        stderr.write(_HINT)
        stderr.flush()
        return 2
    except Exception:
        return 1


def run_agy(stdin: TextIO, stdout: TextIO) -> int:
    """PreToolUse of Antigravity: the decision is JSON on stdout, and "allow" leaves the call to its own rules."""
    decision = {"decision": "allow"}
    try:
        payload = json.loads(stdin.read())
        call = payload["toolCall"]
        if call["name"] == "run_command":
            args = call["args"]
            base_cwd = payload.get("cwd")
            arg_cwd = args.get("Cwd")
            if isinstance(arg_cwd, str) and arg_cwd.strip():
                if os.path.isabs(arg_cwd):
                    effective_cwd: object = arg_cwd
                elif isinstance(base_cwd, str) and base_cwd.strip():
                    effective_cwd = str(Path(base_cwd) / arg_cwd)
                else:
                    effective_cwd = None
            else:
                effective_cwd = base_cwd
            if _is_direct_heavy_build(args["CommandLine"], effective_cwd):
                decision = {"decision": "deny", "reason": _HINT_AGY.strip()}
    except Exception:
        pass  # a failure of the hook stops nothing
    stdout.write(json.dumps(decision) + "\n")
    stdout.flush()
    return 0


def main(args: Sequence[str]) -> int:
    if list(args) == ["--agy"]:
        return run_agy(sys.stdin, sys.stdout)
    if args:
        return 1
    return run(sys.stdin, sys.stderr)
