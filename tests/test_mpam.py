from pathlib import Path
import pytest

from clawbox.experiments import mpam


def test_history_rule_matches_command_hash_before_tool_name(monkeypatch):
    from hashlib import sha256
    from clawbox.tuning import clawtune
    cmd = 'cd /testbed && python3 -m pytest tests/test_cache.py'
    key = 'sha256:' + sha256(cmd.encode()).hexdigest()
    monkeypatch.setattr(clawtune, 'shell_command_prefix_tokens', str.split)
    assert mpam.mapped_head(cmd, {key: 15, 'pytest': 0xfff}) == key
    assert mpam.mapped_head(cmd + ' -q', {key: 15, 'pytest': 0xfff}) == 'pytest'
    assert mpam.mapped_head(cmd + ' -q', {key: 15}) is None
    assert mpam.mapped_head('echo ' + key, {key: 15}) is None


def test_long_calls_follow_local_arrivals_even_between_samples(tmp_path, monkeypatch):
    from clawbox.tuning import clawtune
    monkeypatch.setattr(clawtune, 'shell_command_prefix_tokens', str.split)
    monkeypatch.setattr(mpam, 'cache_domain', int)
    clock = [0.]
    monkeypatch.setattr(mpam, 'monotonic', lambda: clock[0])
    events = []
    cfg = mpam.CachePartition('test', 14, (), events.append, tmp_path, tool_masks={'pytest': 0xfff},
                              defer_seconds=10, min_recent_calls=3, occupancy_interval=60)
    cfg.full = {1: 0xfffffff, 2: 0xfffffff}
    for p in cfg._groups().values():
        p.mkdir()
    for i, domain in enumerate((1, 1, 2)):
        leaf = tmp_path / str(i)
        leaf.mkdir()
        (leaf / 'cgroup.threads').write_text(str(i+1))
        cfg.attach(i, 'tool', str(domain), [(i+1, 'vcpu')], leaf)
    assert cfg.acquire(0, 'long', 'pytest')['action'] == 'defer'
    cfg.sample()
    cfg.acquire(1, 'brief', 'pytest')
    assert cfg.release('brief')['ways'] == 28
    clock[0] = 9
    for i in range(3):
        cfg.acquire(2, str(i), 'ls')
    clock[0] = 10
    assert not cfg.sample()
    for i in range(3):
        cfg.acquire(1, f'ls{i}', 'ls')
    assert cfg.sample()[0]['ways'] == 12
    clock[0] = 17
    cfg.acquire(1, 'ls4', 'ls')
    cfg.acquire(1, 'ls5', 'ls')
    clock[0] = 20
    assert not cfg.sample()
    clock[0] = 27
    assert cfg.sample()[0]['action'] == 'relax'
    assert cfg.release('long')['ways'] == 28
    assert not cfg.deferred and not cfg.active_ids()
    assert [e['execution_id'] for e in events if e['action'] == 'assign'] == ['long']


def test_mask_profile_is_stable_across_calls_and_covers_all_widths(tmp_path):
    choices = (0xf, 0xfff, 0xfffffff)
    rule = {'pytest': choices, 'pip': choices, '*': 0xfffffff}
    cfg = mpam.CachePartition('test', 14, (), print, tmp_path, tool_masks=rule)
    assert set(cfg.by_mask) == set(choices)
    selected = [mpam.select_mask(i, 'pytest', choices) for i in range(120)]
    assert selected == [mpam.select_mask(i, 'pytest', list(choices)) for i in range(120)]
    assert set(selected) == set(choices)
    assert selected != [mpam.select_mask(i, 'pip', choices) for i in range(120)]
    assert mpam.select_mask(0, 'pytest', 0xfff) == 0xfff


def test_occupancy_interval_only_throttles_active_samples(tmp_path, monkeypatch):
    clock = [0.]
    monkeypatch.setattr(mpam, 'monotonic', lambda: clock[0])
    cfg = mpam.CachePartition('test', 14, ('pytest',), lambda row: None, tmp_path,
                              occupancy_interval=5.)
    assert cfg.sample() == []
    cfg.busy[1] = 2
    assert cfg.sample()[0]['active_vms'] == 2
    clock[0] = 4.99
    assert cfg.sample() == []
    clock[0] = 5.
    assert cfg.sample()[0]['domain'] == 1
    assert cfg.summary()['occupancy_interval_seconds'] == 5


def test_shared_partition(monkeypatch, tmp_path):
    from clawbox.tuning import clawtune
    monkeypatch.setattr(clawtune, 'shell_command_heads', lambda cmd: cmd.split())
    monkeypatch.setattr(mpam, 'cache_domain', lambda cpus: int(cpus))
    events = []
    cfg = mpam.CachePartition('test', 14, ('pytest',), events.append, tmp_path)
    cfg.full = {1: 0xfffffff, 122: 0xfffffff}
    cfg.limited = 0x3fff
    for p in (cfg.foreground, cfg.background):
        p.mkdir()
    for i in range(3):
        leaf = tmp_path / str(i)
        leaf.mkdir()
        (leaf / 'cgroup.threads').write_text(str(i+1))
        cfg.attach(i, 'tool', '1' if i < 2 else '122', [(i+1, 'vcpu')], leaf)
    assert not cfg.acquire(1, 'ignore', 'git')['release_required']
    cfg.acquire(0, 'a', 'cd pytest')
    cfg.acquire(0, 'b', 'pytest')
    assert cfg.acquire(0, 'short', 'ls')['shared']
    cfg.acquire(1, 'c', 'pytest')
    cfg.acquire(2, 'd', 'pytest')
    assert cfg.busy == {1: 2, 122: 1}
    cfg.release('a')
    cfg.release('c')
    assert cfg.busy[1] == 1
    cfg.release('b')
    assert cfg.busy == {1: 0, 122: 1}
    assert [e['ways'] for e in events if e['action'] == 'mask'] == [14, 14, 28]
    assert cfg.active_ids() == ('d',)
    cfg.stop(True)
    assert not cfg.active_ids()
    assert cfg.sample() == []
    with pytest.raises(RuntimeError):
        cfg.acquire(0, 'new', 'git')


def test_unavailable_or_invalid_resctrl(tmp_path):
    cfg = mpam.CachePartition('test', 14, ('pytest',), print, tmp_path)
    with pytest.raises(RuntimeError, match='mount resctrl'):
        cfg.start()
    info = tmp_path / 'info/L3'
    info.mkdir(parents=True)
    (info / 'cbm_mask').write_text('fff')
    (info / 'min_cbm_bits').write_text('1')
    with pytest.raises(ValueError, match='mpam_background_ways'):
        cfg.start()
    (tmp_path / 'schemata').write_text('L3PRI:1=0\n   L3:1=fff;122=fff\n')
    assert mpam.l3_masks(tmp_path) == {1:4095, 122:4095}


def test_priority_follows_explicit_mask_and_checks_readback(tmp_path, monkeypatch):
    events = []
    cfg = mpam.CachePartition('test', 14, (), events.append, tmp_path,
                              tool_masks={'pytest': 0xfffffff}, mask_priorities={0xfffffff: 3})
    group = cfg.by_mask[0xfffffff]
    group.mkdir()
    cfg._mask(1, 0xfffffff, group)
    assert mpam.l3_masks(group, 'L3PRI') == {1: 3}
    assert events[-1]['l3_priority'] == 3
    assert mpam.l3_masks(group) == {1: 0xfffffff}
    monkeypatch.setattr(mpam, 'l3_masks', lambda path, resource='L3': {1: 0xfffffff if resource=='L3' else 0})
    with pytest.raises(RuntimeError, match='priority readback'):
        cfg._mask(1, 0xfffffff, group)


@pytest.mark.parametrize('default_mask', [0, 0x3fffffc])
def test_per_tool_masks_overlap_restore_and_reattach(monkeypatch, tmp_path, default_mask):
    from clawbox.tuning import clawtune
    monkeypatch.setattr(clawtune, 'shell_command_prefix_tokens', lambda cmd: cmd.split())
    monkeypatch.setattr(mpam, 'cache_domain', lambda cpus: int(cpus))
    events = []
    rule = {'pytest': 0xfffff00, 'pip': 0x3ffff, 'python3': 0x3ffff}
    if default_mask:
        rule['*'] = default_mask
    cfg = mpam.CachePartition('test', 14, (), events.append, tmp_path, tool_masks=rule)
    cfg.full = {1: 0xfffffff}
    for p in cfg._groups().values():
        p.mkdir()
    leaf = tmp_path / 'leaf'
    leaf.mkdir()
    (leaf / 'cgroup.threads').write_text('1\n2')
    cfg.attach(0, 'tool', '1', [(1, 'vcpu')], leaf)
    cfg.attach(0, 'runtime', '1', [(2, 'vcpu')], leaf)
    shared = cfg.by_mask.get(default_mask, cfg.background)
    assert (shared/'tasks').read_text().strip() == '2'
    ordinary = cfg.acquire(0, 'x', 'echo pytest')
    assert not ordinary['release_required'] and ordinary['mask'] == hex(default_mask or cfg.full[1])
    assert cfg.acquire(0, 'p', 'python3 -m pytest')['requested_mask'] == '0xfffff00'
    assert cfg.release('p')['ways'] == (24 if default_mask else 28)
    assert cfg.acquire(0, 'a', 'pip install pkg')['ways'] == 18
    assert cfg.acquire(0, 'b', 'cd repo && python3 -m pytest')['ways'] == 28
    assert cfg.acquire(0, 'c', 'python3 demo.py')['ways'] == 28
    cfg.attach(0, 'tool', '1', [(2, 'vcpu')], leaf)
    assert (cfg.background/'tasks').read_text().strip() == '2'
    assert cfg.release('b')['ways'] == 18
    assert cfg.release('c')['ways'] == 18
    assert cfg.release('a')['ways'] == (24 if default_mask else 28)
    assert (shared/'tasks').read_text().strip() == '2'
    assert [r['ways'] for r in events if r['action'] == 'mask'] == ([24] if default_mask else []) + [20, 18]
    assert not cfg.active_ids() and not cfg.busy[1]
