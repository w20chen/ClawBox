"""Locate the simulator source shipped as part of ClawBox."""
from pathlib import Path


# Git tree of the bundled package (git rev-parse HEAD:serving_sim).
SERVING_SIM_REVISION = 'cb4cfe2ece84ceb46e5dc4608198b8a4400537ef'
SERVING_SIM_UPSTREAM_REVISION = 'ab16142d9835052d5966f3c19679ce6d22789004'


def bundled_simulator_root() -> Path:
    """Return the install/source root containing the bundled serving_sim package."""
    return Path(__file__).resolve().parents[2]


def bundled_continuum_profile() -> Path:
    return bundled_simulator_root() / 'serving_sim/params/continuum/qwen36-r2-sim-prefill.json'


def verify_simulator_source() -> str:
    """Fail if the ClawBox installation omitted required simulator assets."""
    root = bundled_simulator_root()
    required = (
        root / 'serving_sim/setup.py',
        root / 'serving_sim/native/Cargo.toml',
        root / 'serving_sim/routers/dynamo_shim_d66/Cargo.toml',
        root / 'serving_sim/routers/dynamo_thunderagent.yaml',
        root / 'serving_sim/policies/return_cache.py',
        bundled_continuum_profile(),
    )
    missing = [str(path) for path in required if not path.is_file()]
    if missing:
        raise ValueError(
            'ClawBox installation is missing bundled simulator assets: '
            + ', '.join(missing)
            + '; reinstall ClawBox from the complete source tree'
        )
    return SERVING_SIM_REVISION
