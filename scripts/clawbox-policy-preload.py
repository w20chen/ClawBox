"""Preload the SSH shim once per Runtime; fork an isolated child per invocation.

Only the Python imports are shared. Each child receives the caller's arguments,
environment, working directory and actual stdio descriptors, and runs the same
admission/SSH/completion code. A failed handoff is never retried.
"""
import time
_STARTED = time.monotonic()
import array
import json
import os
import signal
import socket
import sys


def _read(connection, size):
    chunks = bytearray()
    while len(chunks) < size:
        chunk = connection.recv(size - len(chunks))
        if not chunk:
            raise RuntimeError('SSH preload connection closed before completion')
        chunks.extend(chunk)
    return bytes(chunks)


def client(path, arguments):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.connect(path)
        payload = json.dumps(dict(argv=arguments, env=dict(os.environ), cwd=os.getcwd(),
                                  started=_STARTED)).encode()
        if len(payload) > 8 * 1024 * 1024:
            raise ValueError('SSH preload invocation exceeds 8 MiB')
        rights = array.array('i', [0, 1, 2])
        # Send descriptors with the fixed-size header, then the payload. The
        # server completes partial stream reads before launching any command.
        header = len(payload).to_bytes(4, 'big')
        sent = connection.sendmsg([header], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, rights)])
        connection.sendall(header[sent:] + payload)
        def forward(signum, _frame):
            connection.sendall(bytes([signum]))
        handlers = {sig: signal.signal(sig, forward)
                    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
        try:
            return int.from_bytes(_read(connection, 4), 'big', signed=True)
        finally:
            for sig, handler in handlers.items():
                signal.signal(sig, handler)


def _invocation(connection, namespace):
    import threading
    descriptors = array.array('i')
    finished = threading.Event()
    try:
        header, controls, flags, _ = connection.recvmsg(4, socket.CMSG_SPACE(3 * descriptors.itemsize))
        for level, kind, data in controls:
            if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                descriptors.frombytes(data[:len(data) - len(data) % descriptors.itemsize])
        if flags & socket.MSG_CTRUNC or len(descriptors) != 3:
            raise ValueError('SSH preload requires exactly three stdio descriptors')
        header += _read(connection, 4 - len(header))
        length = int.from_bytes(header, 'big')
        if not 0 < length <= 8 * 1024 * 1024:
            raise ValueError('invalid SSH preload invocation size')
        payload = json.loads(_read(connection, length))
        for target, descriptor in enumerate(descriptors):
            os.dup2(descriptor, target)
        for descriptor in descriptors:
            os.close(descriptor)
        descriptors = array.array('i')
        os.chdir(payload['cwd'])
        os.environ.clear()
        os.environ.update(payload['env'])
        sys.argv = [namespace['__file__'], *payload['argv']]
        namespace['main'].__globals__['_IMPORT_STARTED'] = payload['started']
        # Client process-group cancellation must reach the existing SSH
        # cancellation handler, which reaps SSH before posting completion.
        def watch_client():
            while not finished.is_set():
                try:
                    message = connection.recv(1)
                except OSError:
                    message = b''
                if finished.is_set():
                    return
                signum = message[0] if message else signal.SIGTERM
                if signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                    os.kill(os.getpid(), signum)
                if not message:
                    return
        threading.Thread(target=watch_client, daemon=True).start()
        code = namespace['main']()
    except BaseException as exc:
        print(f'ClawBox SSH preload failed: {type(exc).__name__}: {exc}', file=sys.stderr)
        code = 125
    finally:
        finished.set()
        for descriptor in descriptors:
            os.close(descriptor)
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        connection.sendall(int(code).to_bytes(4, 'big', signed=True))
    except OSError:
        pass  # The caller cancelled or exited; never reexecute its command.


def serve(path, shim):
    import runpy
    namespace = runpy.run_path(shim, run_name='clawbox_preloaded_ssh')
    def reap(_signum, _frame):
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            pass
    signal.signal(signal.SIGCHLD, reap)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        # The session directory is private. Refuse to replace an existing
        # listener, including a stale one: setup must use a fresh session.
        listener.bind(path)
        os.chmod(path, 0o600)
        listener.listen(64)
        with open(path + '.ready', 'x') as ready:
            ready.write(str(os.getpid()))
        while True:
            connection, _ = listener.accept()
            try:
                pid = os.fork()
            except BaseException:
                connection.close()
                raise
            if pid == 0:
                signal.signal(signal.SIGCHLD, signal.SIG_DFL)
                listener.close()
                try:
                    _invocation(connection, namespace)
                finally:
                    connection.close()
                    os._exit(0)
            connection.close()


if __name__ == '__main__':
    if sys.argv[1] == 'serve':
        serve(sys.argv[2], sys.argv[3])
    else:
        try:
            raise SystemExit(client(sys.argv[2], sys.argv[3:]))
        except (OSError, RuntimeError, ValueError) as exc:
            print(f'ClawBox SSH preload unavailable: {exc}', file=sys.stderr)
            raise SystemExit(125)
