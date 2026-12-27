"""Install the SSH shim and optionally a native client for its preload server."""
import os
import py_compile
import shlex
import shutil
import subprocess
import sys
from pathlib import Path


CLIENT_SOURCE = Path(__file__).resolve().with_name('clawbox-policy-preload.c')
IMAGE_CLIENT = Path('/usr/local/lib/clawbox/clawbox-policy-preload')


def build_client(output: Path) -> Path | None:
    compiler = shutil.which('cc') or shutil.which('gcc')
    if not compiler:
        return None
    subprocess.run([compiler, '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror',
                    str(CLIENT_SOURCE), '-o', str(output)], check=True)
    return output


def native_client(launcher: Path) -> Path | None:
    baked_source = IMAGE_CLIENT.with_suffix('.c')
    if (os.access(IMAGE_CLIENT, os.X_OK) and baked_source.is_file()
            and baked_source.read_bytes() == CLIENT_SOURCE.read_bytes()):
        return IMAGE_CLIENT
    return build_client(launcher.with_name(launcher.name + '-client').resolve())


def install(source: Path, launcher: Path, preload_source: Path | None = None,
            startup_timeout_seconds: float = 15) -> None:
    bytecode = launcher.with_name(launcher.name + '.pyc').resolve()
    py_compile.compile(str(source), cfile=str(bytecode), doraise=True)
    # Compile and execute with the same guest interpreter. The shim uses only
    # the stdlib; site-package discovery is unnecessary for every Tool call.
    command = [sys.executable, '-S', str(bytecode)]
    if preload_source is not None:
        import time
        native = native_client(launcher)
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
        command = ([str(native), endpoint] if native else
                   [sys.executable, '-S', str(preload), 'client', endpoint])
    launcher.write_text('#!/bin/sh\nexec ' + shlex.join(command) + ' "$@"\n', encoding='utf-8')
    launcher.chmod(0o755)


if __name__ == '__main__':
    if sys.argv[1:] == ['--build-client']:
        if not build_client(IMAGE_CLIENT):
            IMAGE_CLIENT.unlink(missing_ok=True)
    else:
        install(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]) if len(sys.argv) > 3 else None,
                float(sys.argv[4]) if len(sys.argv) > 4 else 15)
