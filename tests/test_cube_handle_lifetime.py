import pytest

from clawbox.cube.client import CubeSandboxClient


@pytest.mark.parametrize('method', ['connect_sandbox', 'crash_rollback_sandbox'])
def test_repeated_restore_closes_obsolete_handles_without_destroying_vm(method):
    live = set()

    class Handle:
        def __init__(self, sandbox_id):
            self.sandbox_id = sandbox_id
            self.cycle = self
            live.add(self)

        def close(self):
            live.remove(self)

        def kill(self):
            pytest.fail('Replacing a client must not destroy the VM')

        @classmethod
        def connect(cls, sandbox_id, **kwargs):
            return cls(sandbox_id)

        crash_rollback = connect

    client = CubeSandboxClient(sandbox_class=Handle)
    for _ in range(100):
        current = getattr(client, method)('sandbox')
        assert live == {current}
        assert client._handles['sandbox'] is current


@pytest.mark.parametrize('method', ['connect_sandbox', 'crash_rollback_sandbox'])
def test_failed_restore_keeps_existing_handle(method, monkeypatch):
    monkeypatch.setattr('clawbox.cube.api_retry.time.sleep', lambda _: None)
    class Handle:
        closed = False

        def close(self):
            self.closed = True

        @classmethod
        def connect(cls, sandbox_id, **kwargs):
            raise ValueError('invalid request')

        crash_rollback = connect

    client = CubeSandboxClient(sandbox_class=Handle)
    previous = Handle()
    client._handles['sandbox'] = previous
    with pytest.raises(RuntimeError, match='idempotent Cube API operation failed'):
        getattr(client, method)('sandbox')
    assert client._handles['sandbox'] is previous
    assert not previous.closed
