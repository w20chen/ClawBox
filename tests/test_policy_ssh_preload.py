"""Real Linux descriptor transfer, isolation, cancellation and fail-closed handoff."""
import concurrent.futures
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(sys.platform != 'linux', reason='Runtime uses Linux fork and SCM_RIGHTS')


@pytest.fixture
def installed(tmp_path):
    source = tmp_path / 'shim.py'
    source.write_text('''import os,sys,json,time,signal
_IMPORT_STARTED=time.monotonic()
state=[]
def main():
    if sys.argv[1]=='wait':
        signal.signal(signal.SIGTERM, lambda *_: state.append('cancelled'))
        print('ready',flush=True)
        while not state:time.sleep(.01)
        print('completion',flush=True)
        return 124
    print(json.dumps(dict(args=sys.argv[1:],data=sys.stdin.read(),cwd=os.getcwd(),
                         env=os.getenv('TEST_CALL'),state=state,bootstrap=time.monotonic()-_IMPORT_STARTED)))
    state.append('private')
    print('stderr intact',file=sys.stderr)
    return 7
''')
    launcher = tmp_path / 'ssh'
    subprocess.run([sys.executable, '-S', str(ROOT/'scripts/compile-policy-ssh.py'), str(source),
                    str(launcher), str(ROOT/'scripts/clawbox-policy-preload.py')], check=True)
    pid = int((tmp_path/'policy-preload.sock.ready').read_text())
    try:
        yield launcher, pid
    finally:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


def test_preloaded_calls_keep_stdio_arguments_environment_and_isolation(installed, tmp_path):
    launcher, _ = installed
    def invoke(index):
        cwd=tmp_path/str(index);cwd.mkdir()
        args=[str(index), "quotes'\" $;\n", '中文']
        result=subprocess.run([str(launcher),*args], input='input\n'+str(index),
            env={**os.environ,'TEST_CALL':str(index)},cwd=cwd,capture_output=True,text=True)
        assert result.returncode==7 and result.stderr=='stderr intact\n'
        value=json.loads(result.stdout)
        assert value['args']==args and value['data']=='input\n'+str(index)
        assert value['env']==str(index) and value['cwd']==str(cwd) and value['state']==[]
        assert 0<=value['bootstrap']<5
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(invoke, range(12)))


def test_cancellation_reaches_worker_and_waits_for_completion(installed):
    launcher, _ = installed
    process=subprocess.Popen([str(launcher),'wait'],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    try:
        assert process.stdout.readline().strip()=='ready'
        process.terminate()
        out,err=process.communicate(timeout=10)
        assert process.returncode==124 and out=='completion\n' and not err
    finally:
        if process.poll() is None:
            process.kill();process.wait()


def test_unavailable_preload_fails_without_fallback_execution(installed):
    launcher,pid=installed
    os.kill(pid,signal.SIGTERM)
    for _ in range(200):
        # The listener closes on daemon exit, even though its pathname remains.
        import socket
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as sock:
            try:sock.connect(str(launcher.parent/'policy-preload.sock'))
            except OSError:break
        time.sleep(.01)
    result=subprocess.run([str(launcher),'would-execute'],capture_output=True,text=True,timeout=5)
    assert result.returncode==125 and not result.stdout
    assert 'preload unavailable' in result.stderr
