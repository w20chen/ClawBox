"""Install the stdlib-only SSH shim once, avoiding compilation on every call."""
import py_compile
import shlex
import sys
from pathlib import Path


def install(source: Path, launcher: Path, preload_source: Path | None = None,
            startup_timeout_seconds: float = 15) -> None:
    bytecode = launcher.with_name(launcher.name + '.pyc').resolve()
    py_compile.compile(str(source), cfile=str(bytecode), doraise=True)
    # Compile and execute with the same guest interpreter. The shim uses only
    # the stdlib; site-package discovery is unnecessary for every Tool call.
    command = [sys.executable, '-S', str(bytecode)]
    if preload_source is not None:
        import subprocess
        import time
        preload = launcher.with_name(launcher.name + '-preload.pyc').resolve()
        py_compile.compile(str(preload_source), cfile=str(preload), doraise=True)
        endpoint = str(launcher.with_name('policy-preload.sock').resolve())
        with launcher.with_name('policy-preload.log').open('xb') as log:
            process = subprocess.Popen(
                [sys.executable, '-S', str(preload), 'serve', endpoint, str(bytecode)],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        deadline = time.monotonic() + startup_timeout_seconds
        while not Path(endpoint + '.ready').exists():
            if process.poll() is not None or time.monotonic() >= deadline:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
                raise RuntimeError('SSH preload did not start; inspect policy-preload.log and use a fresh session directory')
            time.sleep(.01)
        command = [sys.executable, '-S', str(preload), 'client', endpoint]
    launcher.write_text('#!/bin/sh\nexec ' + shlex.join(command) + ' "$@"\n', encoding='utf-8')
    launcher.chmod(0o755)


if __name__ == '__main__':
    install(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]) if len(sys.argv) > 3 else None,
            float(sys.argv[4]) if len(sys.argv) > 4 else 15)
