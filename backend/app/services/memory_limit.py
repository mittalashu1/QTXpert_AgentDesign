"""How close this container is to the memory limit at which it is ended."""
import ctypes
import gc
from pathlib import Path
from typing import Optional

_CGROUP = Path("/sys/fs/cgroup")


def _number(path: Path) -> Optional[int]:
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        # "max" means that no limit is set.
        return None


def _usage(path: Path, names: tuple[str, ...]) -> Optional[int]:
    try:
        rows = dict(line.split() for line in path.read_text().splitlines())
        return sum(int(rows[name]) for name in names)
    except (OSError, ValueError, KeyError):
        return None


def memory_used_share(root: Path = _CGROUP) -> Optional[float]:
    """Share of the limit held by memory that the system cannot reclaim."""
    for limit_path, stat_path, names in (
        (root / "memory.max", root / "memory.stat", ("anon", "shmem")),
        (root / "memory/memory.limit_in_bytes", root / "memory/memory.stat", ("total_rss", "total_shmem")),
    ):
        limit = _number(limit_path)
        used = _usage(stat_path, names)
        # Version 1 reports a limit near 2**63 when none is set.
        if limit and used is not None and limit < 2**50:
            return used / limit
    return None


def release_unused_memory() -> None:
    """Give memory that Python no longer uses back to the system.

    Without this the server keeps growing after each crawl, until too little is
    left to open a browser.
    """
    gc.collect()
    try:
        ctypes.CDLL(None).malloc_trim(0)
    except (AttributeError, OSError, TypeError):
        # Only the GNU C library has this call.
        pass
