"""Known read-only/untouched guest RAM witness for the existing qualifier."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import struct

from .congestion import locate_cgroup


def verify_same_file_pages(vm, cache, cgroup_root):
    from .page_access import _map_entries, PAGEMAP_PRESENT, PAGEMAP_PFN_MASK
    cgroup = locate_cgroup(vm.sandbox_id, cgroup_root)
    entries = [(pid, item) for pid in (cgroup / 'cgroup.procs').read_text().split()
               for item in _map_entries(Path('/proc') / pid / 'maps')]
    def pfn(pid, address):
        with open(f'/proc/{pid}/pagemap', 'rb', buffering=0) as stream:
            value, = struct.unpack('<Q', os.pread(stream.fileno(), 8, address // 4096 * 8))
        return value & PAGEMAP_PFN_MASK if value & PAGEMAP_PRESENT else 0
    shared = 0
    for key, (_stamp, mapping) in cache._entries.items():
        for pid, item in entries:
            if (item.device, item.inode) != key[:2]:
                continue
            first = max(item.offset, mapping.offset)
            end = min(item.offset + item.end - item.start, mapping.offset + mapping.length)
            for offset in range(first, end, 4096):
                guest = pfn(pid, item.start + offset - item.offset)
                keeper = pfn('self', mapping.address + offset - mapping.offset)
                if guest and keeper and guest == keeper:
                    shared += 1
                    break
            if shared:
                break
        if shared:
            break
    if not shared:
        raise RuntimeError('restored VM did not share a physical SSD page with the pinned cache')
    return dict(same_ssd_inode_and_pfn_verified=True, shared_page_witnesses=shared,
                **cache.metrics())


WITNESS = r'''
import ctypes, hashlib, json, mmap, os, signal, struct
from pathlib import Path
size=16*1024*1024
ram=mmap.mmap(-1,size,flags=mmap.MAP_PRIVATE|mmap.MAP_ANONYMOUS)
ram.madvise(mmap.MADV_NOHUGEPAGE)
ram[:]=os.urandom(size)
address=ctypes.addressof(ctypes.c_char.from_buffer(ram))
page=os.sysconf('SC_PAGE_SIZE')
with open('/proc/self/pagemap','rb',buffering=0) as f:
 entries=struct.unpack('<'+'Q'*(size//page),os.pread(f.fileno(),size//page*8,address//page*8))
gpas=[(entry & ((1<<55)-1))*page for entry in entries]
if any(gpa==0 for gpa in gpas): raise RuntimeError('guest PFNs unavailable')
# Separate regions avoid classifying two subpages of one host THP as independent.
hot=list(range(0,2*1024*1024,page))
cold=list(range(12*1024*1024,size,page))
expected=sum(ram[i] for i in hot)
def read_hot(*_):
 value=sum(ram[i] for i in hot)
 if value!=expected: raise RuntimeError('RAM witness changed across snapshot')
 Path('/tmp/clawbox-access-done').write_text(str(value))
signal.signal(signal.SIGUSR1,read_hot)
Path('/tmp/clawbox-access-witness.json').write_text(json.dumps(dict(pid=os.getpid(),
 hot=[gpas[i//page] for i in hot],cold=[gpas[i//page] for i in cold],expected=expected)))
while True: signal.pause()
'''


def start_witness(vm):
    result = vm.sandbox.commands.run(
        "rm -f /tmp/clawbox-access-witness.json /tmp/clawbox-access-done; "
        f"nohup python3 -c {shlex.quote(WITNESS)} >/tmp/clawbox-access-witness.log 2>&1 & "
        "for i in $(seq 1 200); do test -s /tmp/clawbox-access-witness.json && "
        "cat /tmp/clawbox-access-witness.json && exit 0; sleep 0.05; done; "
        "cat /tmp/clawbox-access-witness.log >&2; exit 1", timeout=30)
    if result.exit_code:
        raise RuntimeError('could not start hotset guest witness: ' + result.stderr)
    return json.loads(result.stdout)


def sample_witness(vm, controller, witness, cgroup_root, label):
    cgroup = locate_cgroup(vm.sandbox_id, cgroup_root)
    vm.sandbox.commands.run('rm -f /tmp/clawbox-access-done', timeout=10)
    controller.tool_begin(vm, label, cgroup)
    try:
        result = vm.sandbox.commands.run(
            f"kill -USR1 {witness['pid']}; "
            "for i in $(seq 1 200); do test -s /tmp/clawbox-access-done && "
            "cat /tmp/clawbox-access-done && exit 0; sleep 0.01; done; exit 1", timeout=15)
        if result.exit_code or result.stdout.strip() != str(witness['expected']):
            raise RuntimeError('read-only RAM witness did not survive or complete')
        controller.tool_end(vm, label)
    except BaseException:
        controller.tool_end(vm, label, cancelled=True)
        raise
    learned = controller.working_set.profile(vm)
    hit = sum(gpa in learned for gpa in witness['hot'])
    false_hot = sum(gpa in learned for gpa in witness['cold'])
    proof = dict(label=label, read_pages=len(witness['hot']), learned_read_pages=hit,
        untouched_pages=len(witness['cold']), learned_untouched_pages=false_hot,
        hot_recall=hit / len(witness['hot']), cold_false_positive_ratio=false_hot / len(witness['cold']))
    # Conservative host-folio attribution may include neighbors, but must still
    # distinguish a separate, untouched allocation from the accessed region.
    if proof['hot_recall'] < .95 or proof['cold_false_positive_ratio'] > .1:
        raise RuntimeError(f'page-idle did not distinguish read-only and untouched guest pages: {proof}')
    return proof
