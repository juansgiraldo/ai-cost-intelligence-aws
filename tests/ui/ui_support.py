"""Streams and text helpers for the styled output's tests."""

import fcntl
import io
import os
import pty
import re
import select
import struct
import subprocess
import sys
import termios
import time
from pathlib import Path

COMMAND = str(Path(sys.executable).with_name("ai-cost-intelligence"))

SGR = re.compile(r"\x1b\[[0-9;]*m")
"""The colour and style sequences Rich writes; nothing else may reach the terminal."""


class Terminal(io.StringIO):
    """A stream that says it is a terminal."""

    def isatty(self) -> bool:
        return True


class ClosedTerminal(Terminal):
    """A terminal whose reader has gone: every write fails as a closed pipe does."""

    def write(self, text: str) -> int:
        raise BrokenPipeError(32, "Broken pipe")


def plain(text: str) -> str:
    """Terminal output without its style sequences."""
    return SGR.sub("", text)


def flat(text: str) -> str:
    """Output reduced to its characters, without borders, spaces or line breaks, so that a
    value folded across lines can still be found whole."""
    return re.sub(r"[\s│╭╮╰╯─]", "", plain(text))


def under_terminal(args: list[str], env: dict[str, str], cwd: Path, columns: int):
    """The installed command run with a pseudo-terminal as its standard input, output and
    error, `columns` wide. Returns its exit status and everything it wrote."""
    leader, follower = pty.openpty()
    fcntl.ioctl(follower, termios.TIOCSWINSZ, struct.pack("HHHH", 60, columns, 0, 0))
    process = subprocess.Popen(
        [COMMAND, *args],
        stdin=follower,
        stdout=follower,
        stderr=follower,
        cwd=cwd,
        env=env,
        close_fds=True,
    )
    os.close(follower)
    chunks = []
    deadline = time.monotonic() + 120
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([leader], [], [], 1)
            if ready:
                try:
                    data = os.read(leader, 65536)
                except OSError:
                    break
                if not data:
                    break
                chunks.append(data)
            elif process.poll() is not None:
                break
        status = process.wait(timeout=60)
    finally:
        if process.poll() is None:
            process.kill()
        os.close(leader)
    return status, b"".join(chunks).decode("utf-8").replace("\r\n", "\n")


def dimmed(shown: str, needle: str) -> bool:
    """Whether the first `needle` in styled output starts a dimmed span. Rich opens each span
    with one SGR sequence and closes it with a reset, so the sequence right before it is the
    whole style; colour parameters (38/48;5;n and 38/48;2;r;g;b) are skipped."""
    start = shown.index(needle)
    opened = [m for m in SGR.finditer(shown, 0, start) if m.end() == start]
    if not opened:
        return False
    params = [int(p or 0) for p in opened[-1].group()[2:-1].split(";")]
    index = 0
    while index < len(params):
        if params[index] in (38, 48):
            index += 3 if params[index + 1] == 5 else 5
            continue
        if params[index] == 2:
            return True
        index += 1
    return False
