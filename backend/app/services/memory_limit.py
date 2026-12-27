"""How close this container is to the memory limit at which it is ended."""
import ctypes
import gc
from pathlib import Path
from typing import Optional

_CGROUP = Path("/sys/fs/cgroup")
_highest_share = 0.0


def _number(path: Path) -> Optional[int]:
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        # "max" means that no limit is set.
        return None


def _usage(path: Path, names: tuple[str, ...]) -> Optional[int]:
    try:
        rows = dict(line.split() for line in path.read_text().splitlines())
        # The system's own memory for open files, connections and processes counts too.
        kernel = max(0, int(rows.get("kernel", 0)) - int(rows.get("slab_reclaimable", 0)))
        return sum(int(rows[name]) for name in names) + kernel
    except (OSError, ValueError, KeyError):
        return None


def memory_used_share(root: Path = _CGROUP) -> Optional[float]:
    """Share of the limit held by memory that the system cannot reclaim."""
    global _highest_share
    for limit_path, stat_path, names in (
        (root / "memory.max", root / "memory.stat", ("anon", "shmem")),
        (root / "memory/memory.limit_in_bytes", root / "memory/memory.stat", ("total_rss", "total_shmem")),
    ):
        limit = _number(limit_path)
        used = _usage(stat_path, names)
        # Version 1 reports a limit near 2**63 when none is set.
        if limit and used is not None and limit < 2**50:
            _highest_share = max(_highest_share, used / limit)
            return used / limit
    return None


def memory_report(root: Path = _CGROUP) -> dict[str, Optional[int]]:
    """The memory limit and what is used of it, in MB."""
    limit = _number(root / "memory.max") or _number(root / "memory/memory.limit_in_bytes")
    share = memory_used_share(root)
    return {
        "limit_mb": limit // 2**20 if limit and share is not None else None,
        "used_mb": round(share * limit / 2**20) if limit and share is not None else None,
        "highest_mb": round(_highest_share * limit / 2**20) if limit and share is not None else None,
    }


def is_small_server(root: Path = _CGROUP) -> bool:
    """Whether memory is too tight for extras such as video recordings."""
    limit = memory_report(root)["limit_mb"]
    return limit is not None and limit < 1024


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
