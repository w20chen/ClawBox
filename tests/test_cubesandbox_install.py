from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_kubernetes_install_and_launch_commands_are_retired() -> None:
    assert not (ROOT / "scripts" / "install-cubesandbox-kunpeng920.sh").exists()
    assert not (ROOT / "scripts" / "recover-cubesandbox-s3lvol-kunpeng920.sh").exists()
    project = (ROOT / "pyproject.toml").read_text()
    assert "clawbox-cell-controller =" not in project
    assert "clawbox-managed-dispatcher =" not in project


def test_template_helper_exposes_cube_command_ports() -> None:
    helper = (ROOT / "scripts" / "register-cube-template.py").read_text(
        encoding="utf-8"
    )

    assert 'action="append"' in helper
    assert "args.exposed_port or [49983]" in helper
    assert "default=49983" in helper
    assert '"--writable-layer-size", default="20G"' in helper
    assert "writable_layer_size=args.writable_layer_size" in helper


def test_semantic_source_prepare_is_pinned_and_non_destructive() -> None:
    helper = (ROOT / "deploy" / "cubesandbox" / "prepare-semantic-source.sh").read_text(
        encoding="utf-8"
    )
    patch = (ROOT / "deploy" / "cubesandbox" / "semantic-tcp-endpoint.patch").read_text(
        encoding="utf-8"
    )
    hairpin = (ROOT / "deploy" / "cubesandbox" / "hostport-hairpin.patch").read_text(
        encoding="utf-8"
    )
    lifecycle_timing = (
        ROOT / "deploy" / "cubesandbox" / "tiered-memory-api.patch"
    ).read_text(encoding="utf-8")
    control_timeouts = (
        ROOT / "deploy" / "cubesandbox" / "sdk-control-timeouts.patch"
    ).read_text(encoding="utf-8")
    create_timeout = (
        ROOT / "deploy" / "cubesandbox" / "cube-api-create-timeout.patch"
    ).read_text(encoding="utf-8")
    active_irq = (
        ROOT / "deploy" / "cubesandbox" / "irq-routing-active-legacy.patch"
    ).read_text(encoding="utf-8")
    envd_retry = (
        ROOT / "deploy" / "cubesandbox" / "envd-init-retry.patch"
    ).read_text(encoding="utf-8")
    cgroup_reclaim = (
        ROOT / "deploy" / "cubesandbox" / "cgroup-reuse-reclaim.patch"
    ).read_text(encoding="utf-8")
    rustup_url = (
        ROOT / "deploy" / "cubesandbox" / "builder-rustup-url.patch"
    ).read_text(encoding="utf-8")
    pagemap_revision = (
        ROOT / "deploy" / "cubesandbox" / "upstream-pagemap-bit61.revision"
    ).read_text(encoding="utf-8")

    assert "CUBE_SOURCE_TAG=${CUBE_SOURCE_TAG:-v0.7.0}" in helper
    assert "apply --check" in helper
    assert "refusing to overwrite" in helper
    assert ".clawbox-patchset.sha256" in helper
    assert "different or unrecorded ClawBox patch set" in helper
    assert "pointing to a new empty directory" in helper
    assert "/sandboxes/{sandboxID}/ports/{containerPort}" in patch
    assert "SandboxTcpEndpoint" in patch
    assert "get_tcp_endpoint" in patch
    assert "HAIRPIN_PATCH_FILE" in helper
    assert "tcp_hairpin_proxy" in hairpin
    assert "remote_port_mapping" in hairpin
    assert "mvmip_to_ifindex" in hairpin
    assert "TIER_API_PATCH_FILE" in helper
    assert "bounded-async-private-reclaim.patch" in helper
    assert 'PRE_DEVICE_PROXY_PATCH_FILES=("${PRE_PRIVATE_ASYNC_PATCH_FILES[@]}" "$ASYNC_PRIVATE_PATCH_FILE")' in helper
    assert 'PRE_COMPACTION_PATCH_FILES=("${PRE_DEVICE_PROXY_PATCH_FILES[@]}" "$DEVICE_PROXY_PATCH_FILE")' in helper
    assert 'PRE_GUEST_ZERO_PATCH_FILES=("${PRE_COMPACTION_PATCH_FILES[@]}" "$LOCAL_COMPACTION_PATCH_FILE")' in helper
    assert 'PATCH_FILES=("${PRE_GUEST_ZERO_PATCH_FILES[@]}" "$GUEST_ZERO_PATCH_FILE")' in helper
    assert 'previous_compaction_patchset ||' in helper
    assert 'apply --cached --reverse "$GUEST_ZERO_PATCH_FILE"' in helper
    assert 'apply --check "$GUEST_ZERO_PATCH_FILE"' in helper
    guest_zero = (ROOT / 'deploy/cubesandbox/guest-free-page-zero-override.patch').read_text()
    assert 'libc::malloc_trim(0)' in guest_zero
    assert 'drop_caches' not in guest_zero
    assert not any('PUNCH_HOLE' in line for line in guest_zero.splitlines() if line.startswith('+'))
    assert 'lineage-local-compaction.patch' in helper
    assert 'previous_device_proxy_patchset ||' in helper
    assert 'apply --cached --reverse "$LOCAL_COMPACTION_PATCH_FILE"' in helper
    assert 'apply --check "$LOCAL_COMPACTION_PATCH_FILE"' in helper
    assert 'apply --check "$DEVICE_PROXY_PATCH_FILE"' in helper
    assert "previous_private_async_patchset ||" in helper
    assert "device-restore-and-proxy-hardening.patch" in helper
    assert 'apply --check "$ASYNC_PRIVATE_PATCH_FILE"' in helper
    assert "previous_slim_patchset ||" in helper
    assert "CONTROL_TIMEOUT_PATCH_FILE" in helper
    assert "timeout=cfg.request_timeout" in control_timeouts
    assert "CREATE_TIMEOUT_PATCH_FILE" in helper
    assert 'apply_once "$CREATE_TIMEOUT_PATCH_FILE"' in helper
    assert '.route("/sandboxes", post(sandboxes::create_sandbox))' in create_timeout
    assert "Create / Pause / Resume / Connect use the 120s lifecycle budget" in create_timeout
    lifecycle_timeouts = (ROOT / "deploy/cubesandbox/sdk-lifecycle-timeouts.patch").read_text()
    bidirectional_relocation = (
        ROOT / "deploy/cubesandbox/bidirectional-snapshot-relocation.patch"
    ).read_text()
    assert "timeout=cfg.request_timeout" in lifecycle_timeouts
    assert "timeout=self._config.request_timeout" in lifecycle_timeouts
    assert 'apply_once "$LIFECYCLE_TIMEOUT_PATCH_FILE"' in helper
    assert "BIDIRECTIONAL_RELOCATION_PATCH_FILE" in helper
    assert 'snapshot_tier not in {"warm", "cold"}' in bidirectional_relocation
    assert "if storage_domain is not None" in bidirectional_relocation
    assert 'destinationTier != "warm" && destinationTier != "cold"' in bidirectional_relocation
    assert '"clawbox.snapshot.tier":                 destinationTier' in bidirectional_relocation
    assert "invalid snapshot relocation placement" in bidirectional_relocation
    assert "IRQ_ACTIVE_PATCH_FILE" in helper
    assert 'apply_once "$IRQ_ACTIVE_PATCH_FILE"' in helper
    assert "enable_requested" in active_irq
    assert "self.requested.store(true" in active_irq
    assert "ENVD_INIT_RETRY_PATCH_FILE" in helper
    assert 'apply_once "$ENVD_INIT_RETRY_PATCH_FILE"' in helper
    assert "envdInitAttemptTimeout" in envd_retry
    assert "envdInitMaxAttempts" in envd_retry
    assert "CGROUP_RECLAIM_PATCH_FILE" in helper
    assert 'apply_once "$CGROUP_RECLAIM_PATCH_FILE"' in helper
    assert '"memory.reclaim"' in cgroup_reclaim
    assert "fileBytes - shmemBytes" in cgroup_reclaim
    assert "syscall.Write" in cgroup_reclaim
    assert "syscall.EAGAIN" in cgroup_reclaim
    assert "os.WriteFile(path.Join(groupPath, \"memory.reclaim\")" not in cgroup_reclaim
    assert "RUSTUP_URL_PATCH_FILE" in helper
    assert 'apply_once "$RUSTUP_URL_PATCH_FILE"' in helper
    assert "RUSTUP_INIT_URL" in rustup_url
    assert 'apply_upstream_pagemap_fix' in helper
    assert 'refs/pull/1343/head' in helper
    assert '52e5e3d8e647de6e8ca366c2e142e24c9df927ba' in pagemap_revision
    assert 'd6642820704866aa4caa385aeef017df6502a86e' in pagemap_revision
    assert '"phase":       "snapshot_create"' in lifecycle_timing
    assert '"phase":       "swap_out"' in lifecycle_timing
    assert '"duration_ms"' in lifecycle_timing


def test_setup_docs_reject_pod_ip_native_ssh_and_link_from_readme() -> None:
    guide = (ROOT / "docs" / "installation.md").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    assert "semantic TCP endpoint" in guide
    assert "--count 4" in guide
    assert "--count 8" not in guide
    assert "docs/installation.md" in readme
    assert "standalone CubeSandbox" in guide
