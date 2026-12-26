import os
import subprocess
import sys
import time

import pytest

from app.services.child_processes import end_leftovers, memory_by_program, with_descendants

pytestmark = pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="Needs the Linux process list.")


def test_a_program_and_what_it_started_are_ended_but_no_later_process():
    program = subprocess.Popen(
        [sys.executable, "-c", "import subprocess, time; subprocess.Popen(['sleep', '60']); time.sleep(60)"],
    )
    try:
        deadline = time.monotonic() + 10
        while len(family := with_descendants(program.pid)) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert len(family) == 2

        # The same number with another start time belongs to a process that came later.
        assert end_leftovers([(pid, "0") for pid, _ in family]) == 0
        assert program.poll() is None

        assert end_leftovers(family) == 2
        assert program.wait(timeout=10) != 0
    finally:
        program.kill()


def test_memory_is_listed_by_program():
    report = memory_by_program()

    assert set(report) == {"server_mb", "browser_mb", "driver_mb"}
    assert report["server_mb"] > 0
