# Selected Full1280 configuration

This is the maintained **kunpeng** Full1280 default. `baseline.yaml` and
`workload.yaml` are explicit experiment inputs; the CLI does not select them
implicitly. The files preserve the existing workload and arrival schedule.
Their absolute paths and template IDs refer to retained assets on kunpeng,
so they are not a portable fresh-host example. Use [the installation guide](../../../../docs/installation.md)
and [generic examples](../../../../examples/README.md) for a new host.

- ClawBox: `main`; ClawTune: `5fc6e11`.
- GPU: 16 engines (`8A` × 2), native TPOT and decode timing, simulator `ab16142d`.
- Synchronous KB updates, Python preload and 60-second SSH connection reuse.
- Optional snapshot study controls remain disabled; original GPU-aware reclaim,
  incremental CoW, tiered storage, collection and prediction remain enabled.
- Runtime and task templates come from the selected R collector release.
  The abandoned `e2e-targeted-20261203` candidate is not selected.

The [selection manifest](manifest.json) records source revisions and host input
locations. It is maintained configuration metadata. Generated results, template
inventories and validation receipts stay outside Git. See
[FINAL_VERSION.md](../../../../FINAL_VERSION.md) for performance limits.

Run from a ClawBox checkout on the configured kunpeng host:

```bash
baseline=configs/experiments/full1280/kunpeng/baseline.yaml
workload=configs/experiments/full1280/kunpeng/workload.yaml
standard=/home/weitianc/.config/clawbox/standards/e2e-final-20261203

bash scripts/clawbox experiment validate \
  --baseline "$baseline" --workload "$workload" \
  --host-config "$standard/host.yaml" \
  --creation-standard "$standard/creation-standard.json" --inputs
```

Continue with [qualification and launch](../../../../docs/guide.md#daily-use-prepare-once-check-launch)
using these same inputs and a new run ID. Merely moving these files requires no
host apply, image rebuild or retraining. Changing a template, policy, GPU capacity
or timing requires a new qualification and run ID; it must not rewrite a frozen
experiment. Keep the host's saved machine environment and creation standard.
