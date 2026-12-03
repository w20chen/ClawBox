"""Exercise actual Node load hooks and fixed-root validation semantics."""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

PRELOAD = Path(__file__).resolve().parents[1] / 'scripts/openclaw-workdir-preload.mjs'


@pytest.mark.parametrize('mode', ['root_once', 'per_call'])
def test_workdir_cache_preserves_nonroot_failures_and_concurrent_calls(tmp_path, mode):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node required for the installed-module load hook')
    (tmp_path / 'dist').mkdir()
    (tmp_path / 'package.json').write_text('{"type":"module"}')
    (tmp_path / 'dist/browser-bridges-fixture.js').write_text('''
export class Backend {
  constructor(root='/testbed') {
    this.params = {runtimePaths:{remoteWorkspaceDir:root}};
    this.calls = 0;
    this.result = root;
  }
  async ensureRuntime() {}
\tasync validateWorkdir(workdir) {
\t\tawait this.ensureRuntime();
    this.calls++;
    await new Promise(resolve => setTimeout(resolve, 2));
    if (this.failure) throw this.failure;
    return this.result;
  }
}
''', encoding='utf-8', newline='\n')
    script = tmp_path / 'openclaw.mjs'
    script.write_text('''
import assert from 'node:assert/strict';
import {Backend} from './dist/browser-bridges-fixture.js';
const cached = process.env.CLAWBOX_RUNTIME_WORKDIR_VALIDATION === 'root_once';
const b = new Backend();
assert.deepEqual(await Promise.all(Array.from({length:8}, () => b.validateWorkdir('/testbed'))), Array(8).fill('/testbed'));
assert.equal(b.calls, cached ? 1 : 8);
await b.validateWorkdir('/testbed');
assert.equal(b.calls, cached ? 1 : 9);
const before = b.calls;
await b.validateWorkdir('/testbed/sub');
await b.validateWorkdir('/testbed/sub');
assert.equal(b.calls, before + 2);
for (const root of ['/tmp/nested', '/', '/..']) {
  const other = new Backend(root);
  await other.validateWorkdir(root); await other.validateWorkdir(root);
  assert.equal(other.calls, 2);
}
const failed = new Backend();
failed.result = null;
assert.equal(await failed.validateWorkdir('/testbed'), null);
assert.equal(await failed.validateWorkdir('/testbed'), null);
assert.equal(failed.calls, 2);
failed.failure = new Error('transport failure');
await assert.rejects(failed.validateWorkdir('/testbed'), /transport failure/);
failed.failure = null; failed.result = '/testbed';
assert.equal(await failed.validateWorkdir('/testbed'), '/testbed');
assert.equal(failed.calls, 4);
const live = new Backend();
process.env.CLAWBOX_REPLAY_NO_REMOTE_SKILLS = '0';
await live.validateWorkdir('/testbed'); await live.validateWorkdir('/testbed');
assert.equal(live.calls, 2);
console.log('workdir checks passed');
''', encoding='utf-8')
    env = dict(os.environ, CLAWBOX_RUNTIME_WORKDIR_VALIDATION=mode,
               CLAWBOX_REPLAY_NO_REMOTE_SKILLS='1')
    env.pop('NODE_OPTIONS', None)
    result = subprocess.run([node, '--import', PRELOAD.as_uri(), str(script)],
                            env=env, text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == 'workdir checks passed'
    assert ('once per backend' in result.stderr) == (mode == 'root_once')


def test_workdir_patch_rejects_unknown_bundle_shape():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node required')
    result = subprocess.run([node, '--input-type=module', '-e',
        f"import {{patchWorkdirValidation}} from {json.dumps(PRELOAD.as_uri())};"
        "patchWorkdirValidation('async validateWorkdir() {}');"], capture_output=True, text=True)
    assert result.returncode != 0
    assert 'execution.runtime_workdir_validation=per_call' in result.stderr
