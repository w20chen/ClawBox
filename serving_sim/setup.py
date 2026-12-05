"""One CPU-only setup/check/serve/smoke entry point, independent of research environments."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
MOONCAKE_COMMIT = '719735896c86b56fabec6cf3e825fb2ea640597a'
MODELS = {
    'Qwen/Qwen3.6-27B-FP8': 'e89b16ebf1988b3d6befa7de50abc2d76f26eb09',
    'Qwen/Qwen3-32B-FP8': 'aa55da1ecc13d006e8b8e4f54579b1ea8c3db2df',
}
METADATA = ['config.json','tokenizer.json','tokenizer_config.json','preprocessor_config.json',
            'processor_config.json','video_preprocessor_config.json','vocab.json','merges.txt','chat_template.jinja']


def cpu_budget(cores: int) -> list[int]:
    """Limit this process and all subsequently created threads/children, using allowed CPU ids."""
    allowed = sorted(os.sched_getaffinity(0))
    if cores < 1 or cores > len(allowed):
        raise ValueError(f'--cores must be between 1 and {len(allowed)} allowed logical CPUs')
    chosen = allowed[:cores]
    os.sched_setaffinity(0, chosen)
    return chosen


def python_path() -> Path:
    return Path(os.environ.get('SIM_VENV', ROOT/'.venv-sim')).expanduser().resolve()/'bin/python'


def run(command: list[str], **kwargs) -> None:
    import shlex
    print('+ '+shlex.join(map(str,command)), flush=True)
    subprocess.run(list(map(str,command)), check=True, **kwargs)


def setup(cores: int) -> None:
    missing = [name for name in ('uv','git','cargo','cc','docker') if shutil.which(name) is None]
    if missing:
        raise ValueError('install system prerequisites first: '+', '.join(missing))
    run(['docker','info','--format','{{.ServerVersion}}'],stdout=subprocess.DEVNULL)
    python = python_path()
    if not python.exists():
        run(['uv','venv','--python','3.12',str(python.parent.parent)])
    run(['uv','pip','sync','--python',str(python),'--require-hashes',str(ROOT/'serving_sim/requirements.lock')])
    # Fetch tokenizer/processor metadata only, never *.safetensors or model weights.
    run([str(python),'-m','serving_sim.setup','_metadata','--cores',str(cores)])
    env = dict(os.environ, BUILD_JOBS=str(min(cores,6)), JOBS=str(min(cores,6)), PYO3_PYTHON=str(python), SIM_BUILD_CORES=str(cores), SIM_CPUSET=','.join(map(str,sorted(os.sched_getaffinity(0)))))
    run(['bash',str(ROOT/'serving_sim/native/build.sh')],env=env)
    run(['bash',str(ROOT/'serving_sim/routers/dynamo_shim_d66/build.sh')],env=env)
    source = Path(os.environ.get('MOONCAKE_SRC', Path.home()/'.cache/agent-sched-bench/mooncake-v0.3.13.post1')).expanduser()
    if not source.exists():
        source.parent.mkdir(parents=True,exist_ok=True)
        run(['git','clone','--branch','v0.3.13.post1','--recurse-submodules',
             'https://github.com/kvcache-ai/Mooncake.git',str(source)])
    actual = subprocess.check_output(['git','-C',str(source),'rev-parse','HEAD'],text=True).strip()
    if actual != MOONCAKE_COMMIT:
        raise ValueError(f'MOONCAKE_SRC must be pinned to {MOONCAKE_COMMIT}; found {actual}')
    run(['git','-C',str(source),'diff','--quiet','HEAD','--'])
    run(['git','-C',str(source),'submodule','update','--init','--recursive'])
    env['MOONCAKE_SRC'] = str(source)
    run(['bash',str(ROOT/'serving_sim/engine/kv_pool/mooncake_shim/build.sh')],env=env)
    run([str(python),'-m','serving_sim.setup','_check','--cores',str(cores)])


def metadata() -> None:
    from huggingface_hub import snapshot_download
    for model, revision in MODELS.items():
        directory = snapshot_download(model,revision=revision,allow_patterns=METADATA,max_workers=1)
        print(json.dumps(dict(model=model,revision=revision,metadata_directory=directory)),flush=True)


def check() -> None:
    from importlib.metadata import version
    if sys.version_info[:2] != (3,12):
        raise ValueError('simulator requires Python 3.12; run ./sim setup')
    if version('vllm').split('+')[0] != '0.31.0':
        raise ValueError('simulator requires vLLM 0.31.0; run ./sim setup')
    from serving_sim.engine.kv_pool.mooncake import _shim
    from serving_sim.routers.dynamo import _shim as router_shim
    from serving_sim.native import lib
    lib.StepLog(1)
    _shim();router_shim()
    from serving_sim.joined.joined import local_tokenizer_directory
    for model, revision in MODELS.items():
        local_tokenizer_directory(model,revision)
    print(json.dumps(dict(ready=True,python=sys.version.split()[0],vllm=version('vllm'),
                          logical_cpus=sorted(os.sched_getaffinity(0)),gpu_execution=False),indent=2))


def smoke(cores: int, out: Path, topology: str) -> None:
    """A synthetic protocol check, explicitly not a scientific/performance workload."""
    import socket
    import time
    import urllib.request
    import urllib.error
    import uuid
    out.mkdir(parents=True,exist_ok=False)
    catalog = ROOT/'serving_sim/examples/catalog.json'
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    python = str(python_path())
    with (out/'server.log').open('w') as log:
        server=subprocess.Popen([python,'-m','serving_sim','serve','--cores',str(cores),'--topology',topology,
            '--trace-catalog',str(catalog),'--port',str(port),'--out',str(out/'gpu')],stdout=log,stderr=subprocess.STDOUT)
        try:
            url=f'http://127.0.0.1:{port}'
            for _ in range(180):
                if server.poll() is not None:
                    raise RuntimeError(f'service startup failed; inspect {out/"server.log"}')
                try:
                    with urllib.request.urlopen(url+'/openapi.json',timeout=1) as response:
                        if response.status==200:break
                except urllib.error.URLError:time.sleep(.5)
            else:raise RuntimeError('service readiness exceeded 90 seconds')
            sid=str(uuid.uuid4())
            bodies=[dict(session_id=sid,request_id=str(uuid.uuid4()),stream=True,
                messages=[dict(role='user',content='Protocol smoke input; not a benchmark task.')],
                replay=dict(trace_id='protocol-example',call_id=2) if i==0 else {}) for i in range(2)]
            request_file=out/'requests.json';request_file.write_text(json.dumps(bodies,indent=2))
            run([python,'-m','serving_sim.joined.joined_client','--url',url,'--requests',str(request_file),'--out',str(out/'client')])
            responses=json.loads((out/'client/responses.json').read_text())
            assert [row['replay']['call_id'] for row in responses]==[2,3]
            validity=json.loads((out/'gpu/validity.json').read_text())
            assert len(validity['cpu_affinity'])==cores
            request=urllib.request.Request(url+'/v1/chat/completions',json.dumps(bodies[0]).encode(),headers={'Content-Type':'application/json'})
            try:
                urllib.request.urlopen(request)
                raise AssertionError('duplicate request unexpectedly accepted')
            except urllib.error.HTTPError as error:
                detail=json.loads(error.read())['detail']
                assert error.code==409 and detail['replay']['call_id']==2
            cfg=json.loads((out/'gpu/config.json').read_text())
            result=dict(passed=True,simulated_gpus=len(cfg['layout']),simulated_nodes=len({card['node'] for card in cfg['layout']}),duplicate_status=409,topology=topology,kind='synthetic protocol smoke only',cores=cores,
                        cpu_affinity=validity['cpu_affinity'],call_ids=[2,3],sessions=1,calls=2)
            (out/'check.json').write_text(json.dumps(result,indent=2));print(json.dumps(result,indent=2))
        finally:
            server.terminate();server.wait(timeout=30)


def main(argv: list[str] | None = None) -> int:
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command',choices=['setup','check','serve','smoke','_metadata','_check'])
    parser.add_argument('--cores',type=int,default=1,help='logical CPU budget, not simulated GPU count')
    parser.add_argument('--out',type=Path,help='new output directory for serve/smoke')
    parser.add_argument('--topology',default='8A')
    args, remaining=parser.parse_known_args(argv)
    try:
        if args.command not in ('serve','smoke') and (args.out is not None or args.topology != '8A'):
            parser.error('--out/--topology apply to serve or smoke only')
        cpu_budget(args.cores)
        os.environ.update(PYTHONHASHSEED='0',OMP_NUM_THREADS='1',OPENBLAS_NUM_THREADS='1',CUDA_VISIBLE_DEVICES='',TOKENIZERS_PARALLELISM='false')
        os.environ.setdefault('SERVING_SIM_CACHE',str(ROOT/'.sim-cache'))
        os.environ.setdefault('FLASHINFER_WORKSPACE_BASE',str(Path(os.environ['SERVING_SIM_CACHE'])/'flashinfer'))
        if args.command=='_metadata':metadata();return 0
        if args.command=='_check':check();return 0
        if args.command=='setup':
            if remaining:parser.error('unknown setup arguments: '+' '.join(remaining))
            setup(args.cores);return 0
        python=python_path()
        if not python.exists():raise ValueError('simulator environment missing; run ./sim setup --cores N')
        if args.command=='check':
            if remaining:parser.error('unknown check arguments: '+' '.join(remaining))
            run([str(python),'-m','serving_sim.setup','_check','--cores',str(args.cores)]);return 0
        if args.command=='smoke':
            if remaining:parser.error('unknown smoke arguments: '+' '.join(remaining))
            if args.out is None:parser.error('smoke requires --out NEW_DIRECTORY')
            smoke(args.cores,args.out.resolve(),args.topology);return 0
        command=[str(python),'-m','serving_sim','serve','--cores',str(args.cores),'--topology',args.topology,*remaining]
        if args.out is not None:command.extend(['--out',str(args.out)])
        os.execv(str(python),command)
    except (ValueError,OSError,subprocess.CalledProcessError) as error:
        print(f'simulator {args.command} failed: {error}',file=sys.stderr);return 2


if __name__=='__main__':
    raise SystemExit(main())
