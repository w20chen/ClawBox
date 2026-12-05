"""Native serving simulation and workload preparation.
The package root owns CLI dispatch and frozen parameter/golden assets.
"""
import sys as _sys
import types as _types


def _hide_nvml() -> None:
    """Hide NVML from vLLM so every host resolves the device-free platform a host without NVML does.

    vLLM resolves its platform while being imported, through NVML, which ignores CUDA_VISIBLE_DEVICES; on a GPU host
    it then validates the simulated config against that GPU (a V100 rejects FP8). Must run before vLLM's import;
    engine.scheduler_adapter.pin_simulated_platform fails loudly if a device platform was resolved anyway.
    """
    if "vllm" in _sys.modules:
        return

    class NVMLError(Exception):
        pass

    def nvmlInit() -> None:
        raise NVMLError("serving_sim never runs on a device")

    stub = _types.ModuleType("vllm.third_party.pynvml")
    stub.NVMLError, stub.nvmlInit = NVMLError, nvmlInit
    _sys.modules["vllm.third_party.pynvml"] = stub


_hide_nvml()
