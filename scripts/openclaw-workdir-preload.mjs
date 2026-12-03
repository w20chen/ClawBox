// Applied to the installed module in memory; retained Runtime/Tool templates
// remain unchanged. Only the fixed workspace root gets a successful-check cache.
import { registerHooks as registerWorkdirHooks } from 'node:module';
import { realpathSync as workdirRealpath } from 'node:fs';
import { dirname as workdirDirname, join as workdirJoin } from 'node:path';
import { fileURLToPath as workdirFilePath } from 'node:url';

export function patchWorkdirValidation(source) {
  const signature = '\tasync validateWorkdir(workdir) {\n\t\tawait this.ensureRuntime();';
  if (source.split(signature).length !== 2) {
    throw new Error('Unsupported OpenClaw workdir method; use execution.runtime_workdir_validation=per_call');
  }
  return source.replace(signature, `\tasync validateWorkdir(workdir) {
\t\t// Only a direct, fixed root is stable in the supported per-task VM.
\t\t// Explicit subdirectories retain the original per-call validation.
\t\tif (workdir !== this.params.runtimePaths.remoteWorkspaceDir ||
\t\t    !/^\\/[^/.][^/]*$/.test(workdir) ||
\t\t    process.env.CLAWBOX_REPLAY_NO_REMOTE_SKILLS !== "1") {
\t\t\treturn this.clawboxValidateWorkdir(workdir);
\t\t}
\t\tif (!this.clawboxRootValidation) {
\t\t\tthis.clawboxRootValidation = this.clawboxValidateWorkdir(workdir).then(value => {
\t\t\t\tif (!value) this.clawboxRootValidation = null;
\t\t\t\treturn value;
\t\t\t}, error => { this.clawboxRootValidation = null; throw error; });
\t\t}
\t\treturn this.clawboxRootValidation;
\t}
\tasync clawboxValidateWorkdir(workdir) {
\t\tawait this.ensureRuntime();`);
}

if (process.env.CLAWBOX_RUNTIME_WORKDIR_VALIDATION === 'root_once') {
  const workdirDist = workdirJoin(workdirDirname(workdirRealpath(process.argv[1])), 'dist');
  registerWorkdirHooks({
    load(url, context, nextLoad) {
      const loaded = nextLoad(url, context);
      if (!url.startsWith('file:') || loaded.format !== 'module') return loaded;
      const file = workdirFilePath(url);
      if (workdirDirname(file) !== workdirDist || !/[/\\]browser-bridges-[^/\\]+\.js$/.test(file)) return loaded;
      const source = typeof loaded.source === 'string' ? loaded.source : Buffer.from(loaded.source).toString('utf8');
      const patched = patchWorkdirValidation(source);
      process.stderr.write('[clawbox] fixed-root workdir validation: once per backend\n');
      return { ...loaded, source: patched };
    }
  });
}
