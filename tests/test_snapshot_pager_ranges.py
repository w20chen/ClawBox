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


@pytest.mark.skipif(not sys.platform.startswith('linux') or not shutil.which('gcc'),
                    reason='requires Linux and gcc')
def test_cross_process_qos(tmp_path):
    binary = tmp_path / 'qos'
    subprocess.run(['gcc', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror',
                    str(Path(__file__).with_name('snapshot_qos.c')), '-pthread',
                    '-Wl,-l:libzstd.so.1', '-Wl,-l:libnuma.so.1', '-o', str(binary)], check=True)
    subprocess.run([binary], cwd=tmp_path, timeout=15, check=True)


@pytest.mark.skipif(not sys.platform.startswith('linux') or not shutil.which('gcc'),
                    reason='requires Linux and gcc')
@pytest.mark.parametrize('blocks', [1, 3, 16, None, 128])
def test_pager_cache_and_drain(tmp_path, blocks):
    binary = tmp_path / 'pager-cache'
    flags = [] if blocks is None else [f'-DCB_PAGER_CACHE_BLOCKS={blocks}']
    subprocess.run(['gcc', '-std=gnu11', '-O2', '-Wall', '-Wextra', '-Werror', *flags,
                    str(Path(__file__).with_name('snapshot_pager_cache.c')),
                    '-Wl,--wrap=ioctl,--wrap=syscall', '-pthread',
                    '-Wl,-l:libzstd.so.1', '-Wl,-l:libnuma.so.1', '-o', str(binary)], check=True)
    subprocess.run([binary], cwd=tmp_path, timeout=30, check=True)
