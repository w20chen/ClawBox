"""Private UFFD payload and population counters, independent of process disk I/O."""
from contextlib import ExitStack
import mmap
import struct


LEGACY = ('demand_faults', 'demand_service_ns', 'physical_read_bytes',
          'prefetch_ranges', 'prefetch_service_ns', 'prefetch_physical_read_bytes',
          'decode_ns', 'prefetch_decode_ns')
EXTRA = ('cache_hits', 'cache_misses', 'unique_blocks', 'io_ns', 'copy_ns', 'demand_copy_bytes',
         'prefetch_cache_hits', 'prefetch_cache_misses', 'prefetch_unique_blocks',
         'prefetch_io_ns', 'prefetch_copy_ns', 'prefetch_copy_bytes')
PROFILE = struct.Struct('=13Q')


class FaultEpoch:
    def __init__(self, generation):
        self.cleanup = ExitStack()
        self.generation = generation
        self.layers = []
        self.keys = []
        self.initial = []
        self.previous = {}
        self.stage = 'restore'
        self.runtime_layers = []
        self.verified_bytes = 0

    def attach(self, path):
        with path.open('rb') as stream:
            legacy = self.cleanup.enter_context(mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ))
        if not struct.unpack_from('=Q', legacy)[0]:
            return None
        with path.with_name(path.name+'.v1').open('rb') as stream:
            profile = self.cleanup.enter_context(mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ))
        self.layers.append((legacy, profile))
        snapshot = legacy[:]
        self.initial.append((snapshot, profile[:]))
        return memoryview(snapshot).cast('Q')

    def sample(self, stage):
        totals = dict.fromkeys(LEGACY + EXTRA, 0)
        extended = 0
        for legacy, profile in self.initial or self.layers:
            for key, value in zip(LEGACY, memoryview(legacy[8192:]).cast('Q')):
                totals[key] += value
            attached, *values = PROFILE.unpack(profile)
            extended += bool(attached)
            for key, value in zip(EXTRA, values):
                totals[key] += value
        complete = bool(extended) and extended == len(self.layers)
        delta = {key: value - self.previous.get(key, 0) for key, value in totals.items()
                 if complete or key in LEGACY}
        report = dict(uffd_stage=stage, uffd_stage_start=self.stage,
                      uffd_generation=self.generation, uffd_profile_layers=extended,
                      uffd_attached_layers=len(self.layers), uffd_profile_complete=complete)
        report.update({f'uffd_{key}_delta': value for key, value in delta.items()})
        if complete:
            for prefix in ('', 'prefetch_'):
                hits = delta[prefix+'cache_hits']
                count = hits + delta[prefix+'cache_misses']
                report[f'uffd_{prefix}cache_hit_rate'] = hits/count if count else None
        if stage == 'verified':
            self.verified_bytes = totals['physical_read_bytes']
        self.previous, self.stage = totals, stage
        self.initial.clear()
        return report
