# Optional UFFD prefetch v1

Set `resources.managed_snapshot.async_uffd_prefetch: true` to emit
`{"gpa": 0, "length": 4096, "async": true}` entries in `.managed-hot.json`.
Legacy `[gpa, length]` entries remain synchronous. Upgrade the VMM before
enabling the option; the patched loader uses synchronous submission if any
of the four native control functions are missing.

1. A single owner maps all regions, then calls `cb_pager_enqueue_v1` with
   page-aligned host ranges before `cb_pager_start`. Gaps are skipped. On
   setup failure discard the pager. Starting enables demand faults but
   does not release the prefetch worker.
2. Call `cb_pager_arm_v1` only after successful resume. A demand batch pins
   the published scratch block while copying into its own CLOCK. A fault on
   an unfinished read is replayed via eventfd when the result is ready;
   unrelated faults do not wait. Pressure checks occur between blocks,
   before decompression and before each speculative page copy. A syscall
   already issued to the kernel is not preemptible.
3. `cb_pager_cancel_v1` requests quiescence. `cb_pager_drain_v1` also
   cancels, then joins the worker. Both are idempotent and may race with
   one another and `cb_pager_stats_v1`. Drain is terminal for prefetch,
   not for demand. Stats count completed mapping/block jobs (including
   skipped jobs), actual copied bytes, promotions, yields and errors.
4. Stop guest accesses and external API calls before the single owner calls
   `cb_pager_close`. It drains prefetch before joining demand. Only then
   may the caller unmap RAM, release source objects or unload the library.

## Demand cache

`CB_PAGER_CACHE_BLOCKS` selects 1–128 CLOCK slots per pager at creation.
Missing or invalid values use the build default (64 slots, at most 4 MiB of
payload). Starting async prefetch does not pre-touch those pages. A packed
miss still verifies the whole block. Raw reads stop at the mapping and block
boundaries, except that nearby fragments of the same source can share a read
of up to 32 KiB across gaps of at most two pages each. These clusters get a
CLOCK second chance on insertion; standalone raw demand reads earn it on a
hit. Only the faulting mapping is populated, never the intervening gaps.

## Linux verification

Build `tests/snapshot_prefetch_async.c` with `-std=c11 -O2 -Wall -Wextra
-Werror -pthread -Wl,-l:libzstd.so.1 -Wl,-l:libnuma.so.1`. Run in an empty
disk-backed directory with `CB_STORE_QOS_SHM_PATH=$PWD/pressure` and UFFD
permission. No argument runs the fault/teardown stress test. `bench` runs
61 alternating pairs, each with 8 MiB of packed hot blocks and eight bursts
of eight cold faults interleaved with 4 ms of guest CPU work. Blocking
time includes submission and pager start; total time also includes guest
work and verified hot completion. Times are medians except for fault P99.
