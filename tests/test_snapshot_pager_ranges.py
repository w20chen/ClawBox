"""Check exact UFFD coverage even on Linux hosts without userfaultfd access."""
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.skipif(not sys.platform.startswith("linux") or not shutil.which("gcc"),
                    reason="requires Linux and gcc")
def test_registration_ranges(tmp_path):
    binary = tmp_path / "pager"
    subprocess.run(["gcc", "-std=gnu11", "-Wall", "-Wextra", "-Werror",
                    str(Path(__file__).with_name("snapshot_pager_ranges.c")),
                    "-Wl,--wrap=ioctl", "-pthread", "-Wl,-l:libzstd.so.1",
                    "-Wl,-l:libnuma.so.1", "-o", str(binary)], check=True)
    subprocess.run([binary], check=True)
