"""The programs that this server started, such as browsers and the program that drives them."""
import os
import re
import signal
from pathlib import Path
from typing import Iterable, Optional

_PROC = Path("/proc")
# A process ID can be used again, so remember when each process started as well.
Process = tuple[int, str]


def _started(pid: int, root: Path) -> Optional[tuple[int, str]]:
    """The parent of a process, and when the process started."""
    try:
        # The program's name is in brackets and can itself hold spaces or brackets.
        fields = (root / str(pid) / "stat").read_text().rpartition(")")[2].split()
        return int(fields[1]), fields[19]
    except (OSError, ValueError, IndexError):
        return None


def _running(root: Path) -> dict[int, tuple[int, str]]:
    try:
        pids = [int(entry.name) for entry in root.iterdir() if entry.name.isdigit()]
    except OSError:
        return {}
    return {pid: found for pid in pids if (found := _started(pid, root)) is not None}


def with_descendants(pid: int, root: Path = _PROC) -> list[Process]:
    """A process and all that it started."""
    running = _running(root)
    if pid not in running:
        return []
    family = [pid]
    for parent in family:
        family.extend(child for child, (its_parent, _) in running.items() if its_parent == parent)
    return [(member, running[member][1]) for member in family]


def end_leftovers(processes: Iterable[Process], root: Path = _PROC) -> int:
    """End those of the given processes that still run. Returns how many there were."""
    ended = 0
    for pid, started in processes:
        now = _started(pid, root)
        if now is None or now[1] != started:
            continue
        try:
            os.kill(pid, signal.SIGKILL)
            ended += 1
        except OSError:
            continue
    return ended


def memory_by_program(root: Path = _PROC) -> dict[str, int]:
    """MB held by this server, by the browsers, and by the programs that drive them."""
    totals = {"server_mb": 0.0, "browser_mb": 0.0, "driver_mb": 0.0}
    for pid in _running(root):
        try:
            command = (root / str(pid) / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            held = re.search(r"^RssAnon:\s+(\d+)", (root / str(pid) / "status").read_text(), re.M)
        except OSError:
            continue
        if held is None:
            continue
        program = "driver_mb" if "run-driver" in command else (
            "browser_mb" if "headless_shell" in command or "chrome" in command else "server_mb"
        )
        totals[program] += int(held[1]) / 1024
    return {program: round(held) for program, held in totals.items()}
