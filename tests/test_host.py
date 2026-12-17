from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from clawbox.experiments.host import HostConfig, apply, init_config, load_config


@pytest.mark.parametrize("values", [
    {"local_node": 1}, {"low_gib": 35, "high_gib": 32},
    {"warm_root": "/data", "cold_root": "/data/cold"},
    {"warm_root": "/data/../warm"}, {"warm_gib": -1},
    {"warm_gbi": 100}, {"local_node": "0"}, {"shared_borrow_percent": 101},
    {"tcp_tw_reuse": 3}, {"tcp_tw_reuse": True},
    {"ip_local_port_range": [10000]},
    {"ip_local_port_range": [20000, 10000]},
    {"ip_local_port_range": [True, 65535]},
    {"cube_proxy_connect_timeout_seconds": 2},
    {"cube_proxy_connect_timeout_seconds": True},
    {"cubelet_tap_init_num": 0}, {"cubelet_tap_init_num": True},
    {"cubelet_numa_policy": "bind"}, {"cubelet_numa_policy": False},
    {"cube_master_db_timeout_seconds": 4},
    {"cube_master_db_timeout_seconds": True},
    {"snapshot_compression_binary": "clawbox-zstd-page-snapshot"},
])
def test_invalid_host_plan_rejected(values):
    with pytest.raises(ValidationError):
        HostConfig(**values)


def test_host_init_never_overwrites(tmp_path):
    path = tmp_path / "host.yaml"
    init_config(path)
    before = path.read_bytes()
    assert load_config(path).local_node == 0
    assert load_config(path).cubelet_numa_policy == "local"
    assert load_config(path).snapshot_store_library == "/usr/local/lib/clawbox/libclawbox-snapshot.so"
    with pytest.raises(FileExistsError):
        init_config(path)
    assert path.read_bytes() == before


def test_snapshot_store_library_contract(monkeypatch):
    from clawbox.experiments import host
    checked = []
    monkeypatch.setattr('clawbox.cube.managed_snapshot.NativeStore', lambda path: SimpleNamespace(path=path))
    monkeypatch.setattr('clawbox.experiments.page_access.validate_page_idle_host', lambda: checked.append(True))
    path = HostConfig().snapshot_store_library
    assert host.snapshot_store_library(path) == {
        "path": path, "format": "CBSNAP01", "block_bytes": 65536,
        "ssd_io": "O_DIRECT", "fault_mode": "userfaultfd-missing-shmem",
    }
    assert checked == [True]


def test_network_setting_is_explicit_verified_and_idempotent(monkeypatch):
    from clawbox.experiments import host
    current, writes = [2], []
    def run(*args):
        if args[:3] == ('sudo', '-n', 'sysctl'):
            writes.append(args)
            current[0] = int(args[-1].split('=')[1])
        return str(current[0])
    monkeypatch.setattr(host, '_run', run)
    host.apply_network(HostConfig())
    assert current[0] == 2 and not writes
    host.apply_network(HostConfig(tcp_tw_reuse=1))
    host.apply_network(HostConfig(tcp_tw_reuse=1))
    assert current[0] == 1 and len(writes) == 1
    monkeypatch.setattr(host, '_run', lambda *args: '2')
    with pytest.raises(RuntimeError, match='did not take effect'):
        host.apply_network(HostConfig(tcp_tw_reuse=1))


def test_ephemeral_port_range_is_explicit_verified_and_idempotent(monkeypatch):
    from clawbox.experiments import host

    current, writes = [[10000, 19999]], []

    def run(*args):
        if args[:3] == ('sudo', '-n', 'sysctl'):
            writes.append(args)
            current[0] = [int(value) for value in args[-1].split('=', 1)[1].split()]
        return ' '.join(map(str, current[0]))

    monkeypatch.setattr(host, '_run', run)
    host.apply_network(HostConfig())
    assert current[0] == [10000, 19999] and not writes
    config = HostConfig(ip_local_port_range=[10000, 65535])
    host.apply_network(config)
    host.apply_network(config)
    assert current[0] == [10000, 65535] and len(writes) == 1

    monkeypatch.setattr(host, '_run', lambda *args: '10000 19999')
    with pytest.raises(RuntimeError, match='ip_local_port_range did not take effect'):
        host.apply_network(config)


def test_idle_cube_cache_reclaim_targets_only_empty_numeric_pool_leaves(tmp_path):
    from clawbox.experiments.host import reclaim_idle_cube_file_cache

    def cgroup(path, *, file_bytes, shmem_bytes=0, populated=False):
        path.mkdir()
        (path / "cgroup.events").write_text(f"populated {int(populated)}\n")
        (path / "memory.stat").write_text(
            f"anon 0\nfile {file_bytes}\nshmem {shmem_bytes}\n"
        )
        (path / "memory.reclaim").write_text("")

    (tmp_path / "cgroup.events").write_text("populated 0\n")
    (tmp_path / "memory.stat").write_text("file 100\nshmem 10\n")
    cgroup(tmp_path / "7", file_bytes=70, shmem_bytes=10)
    cgroup(tmp_path / "ignored", file_bytes=30)

    result = reclaim_idle_cube_file_cache(tmp_path)

    assert (tmp_path / "7" / "memory.reclaim").read_text() == "60"
    assert (tmp_path / "ignored" / "memory.reclaim").read_text() == ""
    assert result == {
        "before_bytes": 90,
        "after_bytes": 90,
        "released_bytes": 0,
        "requested_bytes": 60,
        "leaves": 1,
        "partial_reclaims": 0,
    }


def test_cubelet_tap_pool_is_explicit_and_idempotent(monkeypatch):
    from clawbox.experiments import host
    current, writes = [500], []
    monkeypatch.setattr(host, '_cubelet_tap_init_num', lambda: current[0])

    def run(*args):
        writes.append(args)
        current[0] = int(args[-1])
        return ''

    monkeypatch.setattr(host, '_run', run)
    assert not host.apply_cubelet_tap_pool(HostConfig())
    assert host.apply_cubelet_tap_pool(HostConfig(cubelet_tap_init_num=1536))
    assert not host.apply_cubelet_tap_pool(HostConfig(cubelet_tap_init_num=1536))
    assert len(writes) == 1


def test_cube_proxy_timeout_expands_streaming_routes_and_preserves_sidecar():
    from clawbox.experiments.host import _render_cube_proxy_timeout
    text = """location = /_sidecar_resume {
    proxy_connect_timeout 2s;
}
location /sandbox/ {
    proxy_connect_timeout 3s;
}
location /stream {
    include /usr/local/openresty/nginx/conf/includes/envd_streaming_path_route.inc;
}
location /grpc {
    grpc_connect_timeout 3s;
}
"""
    result = _render_cube_proxy_timeout(text, 30, {
        "envd_streaming_path_route.inc": "proxy_connect_timeout 3s;\nproxy_read_timeout 7206s;",
        "envd_streaming_host_route.inc": "proxy_connect_timeout 3s;",
    })
    assert "proxy_connect_timeout 2s;" in result
    assert result.count("proxy_connect_timeout 30s;") == 2
    assert "grpc_connect_timeout 30s;" in result
    assert "envd_streaming_path_route.inc;" not in result


def test_malformed_host_yaml_has_actionable_cli_error(tmp_path, capsys):
    from clawbox.cli import main
    path = tmp_path / "host.yaml"
    path.write_text("warm: [")
    assert main(["experiment", "host", "check", str(path)]) == 1
    assert "cannot read host configuration" in capsys.readouterr().err


def test_failed_preflight_cannot_mutate_host(monkeypatch, tmp_path):
    from clawbox.experiments import host
    from clawbox.experiments import preflight
    monkeypatch.setattr(preflight, 'idle_domain', lambda _: None)
    monkeypatch.setattr(host, "check", lambda _: {"ready_for_apply": False})
    monkeypatch.setattr(host.subprocess, "run", lambda *a, **k: pytest.fail("host mutation"))
    with pytest.raises(ValueError, match="prerequisites failed"):
        apply(HostConfig(), tmp_path / "profile.json")
    assert not (tmp_path / "profile.json").exists()


@pytest.mark.parametrize("changes", [
    {"local_gib": -1}, {"warm_node": 0}, {"high_gib": 40},
    {"local_memory_cgroup": "/sys/fs/cgroup/other"},
])
def test_setup_rejects_invalid_request_before_services(monkeypatch, changes):
    from clawbox.experiments import host_runtime as lab
    values = HostConfig().model_dump()
    values.update(local_memory_cgroup=lab.DEFAULT_LOCAL_CGROUP, profile=Path("absent.json"))
    values.update(changes)
    monkeypatch.setattr(lab, "command", lambda *a, **k: pytest.fail("host mutation"))
    with pytest.raises(ValueError):
        lab.setup(SimpleNamespace(**values))


def test_profile_import_preserves_host_resources(tmp_path):
    import json
    original = tmp_path / "host.json"
    original.write_text(json.dumps({
        "node": "10.0.0.4", "runtime": {"template_id": "runtime"},
        "sandbox": {"template_id": "tool"}, "local_numa_node": 2,
        "warm_numa_node": 3, "local_memory_capacity_mib": 24 * 1024,
        "local_memory_low_watermark_mib": 16 * 1024,
        "local_memory_high_watermark_mib": 20 * 1024,
        "warm_capacity_mib": 32 * 1024, "shared_memory_borrow_limit_mib": 8 * 1024,
        "tcp_tw_reuse": 1,
        "ip_local_port_range": [10000, 65535],
        "cube_proxy_connect_timeout_seconds": 30,
        "cubelet_tap_init_num": 1536,
        "cubelet_numa_policy": "local",
        "cube_master_log_level": "warn",
        "cube_master_db_timeout_seconds": 30,
    }))
    path = tmp_path / "host.yaml"
    init_config(path, original)
    config = load_config(path)
    assert (config.local_node, config.warm_node) == (2, 3)
    assert config.shared_borrow_percent == 25
    assert config.local_gib == 24
    assert config.tcp_tw_reuse == 1
    assert config.ip_local_port_range == [10000, 65535]
    assert config.cube_proxy_connect_timeout_seconds == 30
    assert config.cubelet_tap_init_num == 1536
    assert config.cubelet_numa_policy == "local"
    assert config.cube_master_log_level == "warn"
    assert config.cube_master_db_timeout_seconds == 30


def test_cube_master_database_timeout_is_explicit_and_idempotent(monkeypatch):
    from clawbox.experiments import cube_capacity, host

    current = {"read_timeout": 5, "write_timeout": 5}
    writes = []

    def run(*args):
        writes.append(args)
        current["read_timeout"] = current["write_timeout"] = int(args[-1])
        return '{"changed": true}'

    monkeypatch.setattr(cube_capacity, "database_timeouts", lambda: dict(current))
    monkeypatch.setattr(host, "_run", run)
    assert cube_capacity.apply_database_timeout(30)
    assert not cube_capacity.apply_database_timeout(30)
    assert current == {"read_timeout": 30, "write_timeout": 30}
    assert len(writes) == 1


def test_profile_import_supports_dense_host_without_warm_memory(tmp_path):
    import json
    profile = tmp_path / 'dense.json'
    profile.write_text(json.dumps({'node': 'host', 'runtime': {'template_id': 'runtime'},
        'sandbox': {'template_id': 'tool'}, 'local_memory_capacity_mib': 16*1024,
        'local_numa_node': 0, 'warm_capacity_mib': 0, 'warm_numa_node': None,
        'warm_root': None, 'shared_memory_borrow_limit_mib': None}))
    output = tmp_path / 'dense.yaml'
    init_config(output, profile)
    config = load_config(output)
    assert not config.warm and config.local_gib == 16


def test_detect_adapts_to_single_node_and_saved_settings(tmp_path, monkeypatch):
    from clawbox.experiments import host
    monkeypatch.setattr(host, 'inventory', lambda: {'numa_nodes': [
        {'node': 3, 'cpus': '8-15', 'total_mib': 32 * 1024}]})
    monkeypatch.setenv('CLAWBOX_RUNTIME_TEMPLATE', 'actual-runtime')
    monkeypatch.setenv('CUBE_SOURCE_DIR', '/srv/cube')
    path = tmp_path / 'detected.yaml'
    init_config(path, detect=True)
    config = load_config(path)
    assert not config.warm
    assert config.runtime_template == 'actual-runtime'
    assert config.cube_source == '/srv/cube'
    assert config.compute_nodes[0].numa_node == 3
    assert config.compute_nodes[0].memory_gib == 8
    with pytest.raises(ValueError, match='choose'):
        init_config(path, tmp_path / 'profile.json', detect=True)


def test_doctor_checks_dense_compute_nodes_without_a_shared_node(tmp_path, monkeypatch):
    from clawbox.experiments import host_runtime as lab
    for name, value in {'memory.max': str(16*1024**2), 'memory.swap.max': '0',
                        'cpuset.mems.effective': '0-1', 'cpuset.cpus.effective': '0-7'}.items():
        (tmp_path / name).write_text(value)
    monkeypatch.setattr(lab, 'template_record', lambda _: {'ready': True})
    monkeypatch.setattr(lab, 'command', lambda *args, **kw: 'active' if args[0] == 'systemctl' else 'true')
    monkeypatch.setattr(lab, 'refresh_snapshot_storage', lambda _: True)
    failures = lab.doctor({'node': 'host', 'runtime': {'template_id': 'r'},
        'sandbox': {'template_id': 't'}, 'local_memory_cgroup': str(tmp_path),
        'local_memory_capacity_mib': 16, 'local_memory_high_watermark_mib': 12,
        'shared_memory_borrow_limit_mib': None, 'warm_numa_node': None,
        'compute_nodes': [{'node_id': 'a', 'numa_node': 0, 'cpus': '0-1'},
                          {'node_id': 'b', 'numa_node': 1, 'cpus': '2-3'}]})
    assert 'LOCAL/shared NUMA nodes' not in failures
    assert 'combined live memory.max' not in failures
