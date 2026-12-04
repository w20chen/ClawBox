#ifndef CLAWBOX_SNAPSHOT_STORE_H
#define CLAWBOX_SNAPSHOT_STORE_H
#include <stdint.h>
#include <stddef.h>

/* Immutable 64 KiB blocks. SSD file descriptors use O_DIRECT; only decoded
 * tmpfs pages are mapped by VMs. The ABI deliberately has no legacy formats. */
#define CB_STORE_BLOCK 65536U
#define CB_STORE_ALIGN 4096U
int cb_store_pack(const char *source, const char *destination, int compress);
int cb_store_repack(const char *source, const char *destination, int compress);
int cb_store_copy(const char *source, const char *destination);
void *cb_store_open(const char *container, const char *cache, int numa_node);
int cb_store_fill(void *object, uint64_t offset, uint64_t length);
int cb_store_discard(void *object, uint64_t offset, uint64_t length);
int cb_store_fd(void *object);
uint64_t cb_store_size(void *object);
int cb_store_mapping_fd(void *object);
uint64_t cb_store_mapping_offset(void *object);
int cb_store_direct_mapping(void *object);
void cb_store_close(void *object);
void *cb_pager_create(void);
int cb_pager_map(void *pager, void *object, void *address, uint64_t offset, uint64_t length);
int cb_pager_start(void *pager);
void cb_pager_close(void *pager);
const char *cb_store_error(void);
int cb_store_set_service(const char *socket_path);
#endif
