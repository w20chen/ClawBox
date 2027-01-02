#ifndef CLAWBOX_SNAPSHOT_STORE_H
#define CLAWBOX_SNAPSHOT_STORE_H
#include <stdint.h>
#include <stddef.h>
#define CB_STORE_BLOCK 65536U
#define CB_STORE_ALIGN 4096U
/* Immutable checksummed blocks, direct disk I/O, private anonymous restore.
   Explicit tmpfs tiers retain ordinary memory-file I/O. */
int cb_store_pack(const char *, const char *, int);
/* Returns 1 (and removes partial output) if allocated bytes exceed limit. */
int cb_store_pack_limit(const char *, const char *, int, uint64_t);
/* A caller-owned, zero-initialized word belongs to one background job.
   Cancellation returns 2 and removes unpublished output. */
int cb_store_pack_interruptible(const char *, const char *, int, uint64_t, unsigned *);
int cb_store_cancel_pack(unsigned *);
int cb_store_repack(const char *, const char *, int);
int cb_store_copy(const char *, const char *);
/* Active checkpoints pace background reads in bounded batches. Packing
   remains cancellable at 64 KiB boundaries. Calls may be nested and concurrent. */
int cb_store_foreground_begin(void);
int cb_store_foreground_end(void);
void *cb_store_open(const char *);
/* Optional per-layer demand fault window, including its attachment marker. */
int cb_fault_window_bytes(void);
/* Packed layers additionally record demand and prefetch decode time. */
int cb_packed_fault_window_bytes(void);
/* Open an unencoded sparse private increment. Disk-backed files use the same
   direct-I/O pager as packed objects; tmpfs remains an explicit memory tier. */
void *cb_store_open_raw(const char *);
int cb_store_read(void *, uint64_t, uint64_t, void *);
uint64_t cb_store_size(void *);
void cb_store_close(void *);
void *cb_pager_create(void);
/* Submit disjoint, page-aligned private RW anonymous mappings only. Finish
   all mappings before prefetch/start and do not access guest RAM until
   start succeeds. On registration failure discard the pager. */
int cb_pager_map(void *, void *, void *, uint64_t, uint64_t);
int cb_pager_prefetch(void *, void *, uint64_t);
int cb_pager_start(void *);
/* Return guest-reported free pages inside this pager's private anonymous
   mappings. The caller must keep the guest from reusing the range until this
   returns, and mark it dirty in the next snapshot even without a guest write.
   Later faults supply zeroes, never resurrect immutable ancestor contents.
   No file, template, unregistered gap or other VM is changed. */
int cb_pager_discard(void *, void *, uint64_t);
void cb_pager_close(void *);
const char *cb_store_error(void);
#endif
