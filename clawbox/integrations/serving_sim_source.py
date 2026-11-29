"""The single supported simulator revision for new ClawBox experiments."""
from pathlib import Path
import subprocess


SERVING_SIM_REVISION = 'ab16142d9835052d5966f3c19679ce6d22789004'


def verify_simulator_source(root: Path) -> str:
    root = Path(root).resolve()
    revision = subprocess.check_output(
        ['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True,
    ).strip()
    if revision != SERVING_SIM_REVISION:
        raise ValueError(
            f'simulator must use {SERVING_SIM_REVISION}; found {revision}. '
            'Create a separate checkout at the supported commit and update sim_root; '
            'preserve existing experiment sources.'
        )
    if subprocess.run(['git', '-C', str(root), 'diff', '--quiet', 'HEAD', '--']).returncode:
        raise ValueError('simulator has tracked changes; use a separate clean checkout at '
                         + SERVING_SIM_REVISION)
    return revision
