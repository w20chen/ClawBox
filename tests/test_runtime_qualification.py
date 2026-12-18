from types import SimpleNamespace

from clawbox.experiments import runtime_qualification as module


def test_runtime_qualification_uses_first_configured_compute_node():
    resources = SimpleNamespace(
        compute_nodes=(
            SimpleNamespace(numa_node=0, cpus="0-79"),
            SimpleNamespace(numa_node=1, cpus="80-159"),
        ),
        local_numa_node=None,
    )
    assert module._qualification_compute_placement(resources) == (0, "0-79")
