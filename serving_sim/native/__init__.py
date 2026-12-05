"""The simulator's own CPU routines, built by ./sim setup."""
import importlib.machinery
import importlib.util
from pathlib import Path

_loader = importlib.machinery.ExtensionFileLoader(
    'sim_native', str(Path(__file__).parent / 'target/release/libsim_native.so'))
_spec = importlib.util.spec_from_file_location('sim_native', _loader.path, loader=_loader)
lib = importlib.util.module_from_spec(_spec)
_loader.exec_module(lib)
