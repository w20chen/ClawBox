#define _GNU_SOURCE
#include "snapshot_store.h"
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <linux/userfaultfd.h>
#include <pthread.h>
#include <poll.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/eventfd.h>
#include <sys/file.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/statfs.h>
#include <sys/syscall.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/time.h>
#include <time.h>
#include <unistd.h>

size_t ZSTD_compressBound(size_t);
typedef struct ZSTD_CCtx_s ZSTD_CCtx;
ZSTD_CCtx *ZSTD_createCCtx(void);
size_t ZSTD_freeCCtx(ZSTD_CCtx *);
size_t ZSTD_compressCCtx(ZSTD_CCtx *, void *, size_t, const void *, size_t, int);
size_t ZSTD_decompress(void *, size_t, const void *, size_t);
unsigned ZSTD_isError(size_t);
long numa_move_pages(int, unsigned long, void **, const int *, int *, int);

#define CB_MAGIC "CBSNAP01"
#define TMPFS_MAGIC 0x01021994
enum { BLOCK_ZERO, BLOCK_RAW, BLOCK_ZSTD };
struct header {
    char magic[8];
    uint64_t logical_size, blocks, index_bytes, data_offset;
    uint32_t block_size, alignment;
    uint64_t reserved[2];
};
struct entry { uint64_t offset, checksum; uint32_t bytes, encoding; };
struct object {
    int source;
    uint64_t size, blocks, data_offset;
    struct entry *index;
    int raw_source;
    _Atomic uint64_t *faults;
    size_t recorded;
};
struct mapping {
    struct object *object; uintptr_t address; uint64_t offset, length;
    unsigned char *discarded;
};
struct pager {
    int fd, stop, running;
    pthread_t thread;
    struct mapping *maps;
    size_t count, capacity;
    int registered;
    struct object *decoded_object;
    uint64_t decoded_offset;
    unsigned char *decoded;
    pthread_mutex_t fault_lock;
    int fault_lock_ready;
};
static _Thread_local char error_text[512];
static atomic_uint foreground_operations;
static pthread_mutex_t foreground_lock=PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t foreground_idle=PTHREAD_COND_INITIALIZER;
const char *cb_store_error(void) { return error_text; }
static int fail(const char *format, ...) {
    va_list ap; va_start(ap, format); vsnprintf(error_text, sizeof(error_text), format, ap); va_end(ap);
    return -1;
}
static uint64_t aligned(uint64_t value) { return (value + CB_STORE_ALIGN-1) & ~(uint64_t)(CB_STORE_ALIGN-1); }
static void *buffer(size_t size) {
    void *p=NULL; if (posix_memalign(&p, CB_STORE_ALIGN, size)) return NULL; return p;
}
static int read_full(int fd, void *p, size_t bytes, uint64_t offset) {
    size_t done=0;
    while (done<bytes) {
        ssize_t n=pread(fd,(char *)p+done,bytes-done,offset+done);
        if(n<0 && errno==EINTR) continue;
        if(n<=0) return fail("snapshot read at %" PRIu64 ": %s",offset+done,n?strerror(errno):"unexpected EOF");
        done+=(size_t)n;
    }
    return 0;
}
static int write_full(int fd, const void *p, size_t bytes, uint64_t offset) {
    size_t done=0;
    while(done<bytes) {
        ssize_t n=pwrite(fd,(const char *)p+done,bytes-done,offset+done);
        if(n<0 && errno==EINTR) continue;
        if(n<=0) return fail("snapshot write: %s",strerror(errno));
        done+=(size_t)n;
    }
    return 0;
}
static uint64_t checksum(const void *p,size_t bytes) {
    const uint64_t *words=p; uint64_t value=14695981039346656037ULL;
    for(size_t i=0;i<bytes/8;i++) { value^=words[i];value*=1099511628211ULL; }
    return value;
}
static int zero_block(const unsigned char *p,size_t size) {
    const uint64_t *words=(const uint64_t *)p;
    for(size_t i=0;i<size/8;i++) if(words[i]) return 0;
    return 1;
}
int cb_store_foreground_begin(void) {
    atomic_fetch_add_explicit(&foreground_operations,1,memory_order_acq_rel);
    return 0;
}
int cb_store_foreground_end(void) {
    unsigned previous=atomic_fetch_sub_explicit(&foreground_operations,1,memory_order_acq_rel);
    if(!previous) {
        atomic_fetch_add_explicit(&foreground_operations,1,memory_order_release);
        return fail("unbalanced snapshot foreground operation");
    }
    if(previous==1) {
        int error=pthread_mutex_lock(&foreground_lock);
        if(error)return fail("snapshot foreground lock: %s",strerror(error));
        error=pthread_cond_broadcast(&foreground_idle);
        int unlock=pthread_mutex_unlock(&foreground_lock);
        if(error)return fail("snapshot foreground broadcast: %s",strerror(error));
        if(unlock)return fail("snapshot foreground unlock: %s",strerror(unlock));
    }
    return 0;
}
static int cancelled(unsigned *stop) {
    return stop && __atomic_load_n(stop,__ATOMIC_ACQUIRE);
}
int cb_store_cancel_pack(unsigned *stop) {
    if(!stop)return fail("missing pack cancellation word");
    int error=pthread_mutex_lock(&foreground_lock);
    if(error)return fail("snapshot cancellation lock: %s",strerror(error));
    __atomic_store_n(stop,1,__ATOMIC_RELEASE);
    error=pthread_cond_broadcast(&foreground_idle);
    int unlock=pthread_mutex_unlock(&foreground_lock);
    if(error || unlock)return fail("snapshot cancellation wake: %s",strerror(error?error:unlock));
    return 0;
}
/* A continuous stream of overlapping checkpoints need never reach zero.
 * Yield before a new batch of real reads, then allow one MiB of progress.
 * Do not charge sparse holes, or bank credits across idle periods. */
#define BACKGROUND_BATCH (1024U*1024U)
struct background_io { size_t credit; int started; };
static int pace_background(struct background_io *io,size_t bytes,unsigned *stop,int copy) {
    if(cancelled(stop))return 2;
    unsigned active=atomic_load_explicit(&foreground_operations,memory_order_acquire);
    if(!active){io->credit=0;return 0;}
    if(bytes<=io->credit){io->credit-=bytes;return 0;}
    /* Leave short foreground bursts alone. Copies read already compressed
     * data and must finish close to next use, so give them a shorter yield. */
    if(active>4)active=4;
    unsigned us=copy?125*active:(io->started?8000*active:64000);
    struct timespec until;
    if(clock_gettime(CLOCK_MONOTONIC,&until))return fail("snapshot clock: %s",strerror(errno));
    until.tv_nsec+=us*1000L;
    if(until.tv_nsec>=1000000000L){until.tv_sec++;until.tv_nsec-=1000000000L;}
    int error=pthread_mutex_lock(&foreground_lock);
    if(error)return fail("snapshot foreground lock: %s",strerror(error));
    while(!cancelled(stop) && atomic_load_explicit(&foreground_operations,memory_order_acquire)) {
        error=pthread_cond_clockwait(&foreground_idle,&foreground_lock,CLOCK_MONOTONIC,&until);
        if(error==ETIMEDOUT){error=0;break;}
        if(error)break;
    }
    int unlock=pthread_mutex_unlock(&foreground_lock);
    if(error)return fail("snapshot foreground wait: %s",strerror(error));
    if(unlock)return fail("snapshot foreground unlock: %s",strerror(unlock));
    io->started=1;
    io->credit=BACKGROUND_BATCH-bytes;
    return cancelled(stop)?2:0;
}
/* Snapshot objects in tmpfs are the explicitly budgeted memory tiers.  Every
 * disk-backed private object bypasses the host page cache so COLD cannot turn
 * into an unaccounted DRAM tier.  Open first because a new destination has no
 * inode to inspect; Linux permits O_DIRECT to be enabled with F_SETFL. */
static int tier_fd(const char *path,int flags) {
    int fd=open(path,flags|O_CLOEXEC|O_NOFOLLOW,0600);
    if(fd<0) return fail("open %s: %s",path,strerror(errno));
    struct statfs fs;
    if(fstatfs(fd,&fs)) {int error=errno;close(fd);errno=error;return fail("statfs %s: %s",path,strerror(errno));}
    if(fs.f_type!=TMPFS_MAGIC) {
        int current=fcntl(fd,F_GETFL);
        if(current<0 || fcntl(fd,F_SETFL,current|O_DIRECT)) {
            int error=errno;close(fd);errno=error;
            return fail("O_DIRECT required for snapshot disk storage %s: %s",path,strerror(errno));
        }
    }
    return fd;
}
/* Group direct I/O only. Keep block boundaries for cancellation, random
 * access, checksums and independent zstd frames. Charge buffers in register. */
#define PACK_RUN (3U * CB_STORE_BLOCK)
static int pack_file(const char *source,const char *destination,int compress,int repack,uint64_t limit,
                     unsigned *stop) {
    int in=-1,out=-1,rc=-1; void *raw=NULL,*encoded=NULL,*metadata=NULL;
    const int batch=compress && !repack;
    char *input=NULL,*output=NULL;
    uint64_t input_start=0,input_end=0;
    size_t pending=0;
    ZSTD_CCtx *codec=NULL;
    struct entry *old_index=NULL; void *old_payload=NULL;
    struct stat stat; struct header h={0};
    in=tier_fd(source,O_RDONLY); if(in<0) goto done;
    if(fstat(in,&stat) || !S_ISREG(stat.st_mode) || stat.st_size<=0 || stat.st_size%CB_STORE_ALIGN) {
        fail("snapshot input must be a nonempty 4 KiB aligned regular file");goto done;
    }
    h.logical_size=stat.st_size;
    if(repack) {
        void *head=buffer(CB_STORE_ALIGN);struct header old;
        if(!head){fail("repack header allocation failed");goto done;}
        int bad=read_full(in,head,CB_STORE_ALIGN,0);memcpy(&old,head,sizeof(old));free(head);
        if(bad||memcmp(old.magic,CB_MAGIC,8)||old.block_size!=CB_STORE_BLOCK
            ||!old.logical_size||old.logical_size%CB_STORE_ALIGN
            ||old.blocks!=(old.logical_size+CB_STORE_BLOCK-1)/CB_STORE_BLOCK
            ||old.index_bytes!=aligned(old.blocks*sizeof(struct entry))) {fail("invalid repack input");goto done;}
        h.logical_size=old.logical_size;old_index=buffer(old.index_bytes);old_payload=buffer(CB_STORE_BLOCK);
        if(!old_index||!old_payload){fail("repack allocation failed");goto done;}
        if(read_full(in,old_index,old.index_bytes,CB_STORE_ALIGN))goto done;
    }
    memcpy(h.magic,CB_MAGIC,8);h.block_size=CB_STORE_BLOCK;h.alignment=CB_STORE_ALIGN;
    h.blocks=(h.logical_size+CB_STORE_BLOCK-1)/CB_STORE_BLOCK;
    h.reserved[0]=compress?2:1;
    h.index_bytes=aligned(h.blocks*sizeof(struct entry));h.data_offset=CB_STORE_ALIGN+h.index_bytes;
    if(limit && h.data_offset>limit){rc=1;goto done;}
    metadata=buffer(h.data_offset);
    raw=input=buffer(batch?PACK_RUN:CB_STORE_BLOCK);
    if(batch)output=buffer(PACK_RUN);
    if(compress) {
        codec=ZSTD_createCCtx();
        encoded=buffer(aligned(ZSTD_compressBound(CB_STORE_BLOCK)));
    }
    if(!metadata||!input||(batch&&!output)||(compress&&(!codec||!encoded))) {
        fail("snapshot pack allocation failed");goto done;
    }
    memset(metadata,0,h.data_offset);memcpy(metadata,&h,sizeof(h));
    struct entry *index=(struct entry *)((char *)metadata+CB_STORE_ALIGN);
    out=tier_fd(destination,O_RDWR|O_CREAT|O_EXCL);if(out<0) goto done;
    uint64_t cursor=h.data_offset;
    memset(raw,0,CB_STORE_BLOCK);
    uint64_t zero_hash=checksum(raw,CB_STORE_BLOCK);
    size_t tail=h.logical_size%CB_STORE_BLOCK;
    uint64_t tail_zero_hash=tail?checksum(raw,tail):zero_hash;
    struct background_io io={0};
    for(uint64_t i=0;i<h.blocks;i++) {
        if(cancelled(stop)){rc=2;goto done;}
        uint64_t start=i*CB_STORE_BLOCK;size_t length=h.logical_size-start<CB_STORE_BLOCK?h.logical_size-start:CB_STORE_BLOCK;
        if(repack) {
            struct entry *e=&old_index[i];
            if(e->encoding==BLOCK_ZERO) {
                index[i].checksum=length==CB_STORE_BLOCK?zero_hash:tail_zero_hash;
                if(index[i].checksum!=e->checksum){fail("repack zero checksum mismatch");goto done;}
                continue;
            }
            else {
                if(e->bytes>CB_STORE_BLOCK||!e->bytes||e->offset%CB_STORE_ALIGN
                    ||e->encoding>BLOCK_ZSTD){fail("invalid repack block");goto done;}
                if(pace_background(&io,aligned(e->bytes),NULL,0))goto done;
                if(read_full(in,old_payload,aligned(e->bytes),e->offset))goto done;
                if(e->encoding==BLOCK_RAW) {
                    if(e->bytes!=length){fail("invalid repack raw length");goto done;}
                    memcpy(raw,old_payload,length);
                } else {
                    size_t n=ZSTD_decompress(raw,CB_STORE_BLOCK,old_payload,e->bytes);
                    if(ZSTD_isError(n)||n!=length){fail("corrupt repack block");goto done;}
                }
            }
            if(checksum(raw,length)!=e->checksum){fail("repack checksum mismatch");goto done;}
        } else if(start<input_end) {
            raw=input+(start-input_start);
        } else {
            off_t data=lseek(in,start,SEEK_DATA);
            if(data<0 && errno!=ENXIO) {fail("snapshot source requires SEEK_DATA: %s",strerror(errno));goto done;}
            if(data<0 || (uint64_t)data>=start+length) {
                uint64_t stop=data<0?h.blocks:(uint64_t)data/CB_STORE_BLOCK;
                if(stop>h.blocks)stop=h.blocks;
                for(;i<stop;i++)index[i].checksum=(i+1==h.blocks)?tail_zero_hash:zero_hash;
                i--;continue;
            }
            input_start=start;
            input_end=start+length;
            if(batch) {
                off_t hole=lseek(in,data,SEEK_HOLE);
                if(hole<0){fail("snapshot source requires SEEK_HOLE: %s",strerror(errno));goto done;}
                /* Never batch across a complete sparse block. The last
                 * partial block may contain more extents, so read it all. */
                input_end=((uint64_t)hole+CB_STORE_BLOCK-1)/CB_STORE_BLOCK*CB_STORE_BLOCK;
                if(input_end>start+PACK_RUN)input_end=start+PACK_RUN;
                if(input_end>h.logical_size)input_end=h.logical_size;
            }
            raw=input;
            int wait=pace_background(&io,input_end-start,stop,0);
            if(wait){rc=wait;goto done;}
            if(read_full(in,input,input_end-start,start))goto done;
        }
        if(zero_block(raw,length)) {
            index[i].checksum=length==CB_STORE_BLOCK?zero_hash:tail_zero_hash;
            continue;
        }
        index[i].checksum=checksum(raw,length);
        size_t size=length;void *payload=raw;index[i].encoding=BLOCK_RAW;
        if(compress) {
            size=ZSTD_compressCCtx(codec,encoded,aligned(ZSTD_compressBound(CB_STORE_BLOCK)),raw,length,1);
            if(ZSTD_isError(size)) {fail("Zstd compression failed");goto done;}
            if(aligned(size)<length) {payload=encoded;index[i].encoding=BLOCK_ZSTD;memset((char *)encoded+size,0,aligned(size)-size);}
            else size=length;
        }
        index[i].offset=compress?cursor:h.data_offset+start;index[i].bytes=size;
        /* Bound allocated payload, including sparse raw files. No partial
           object is published when a memory-tier reservation is exhausted. */
        if(limit && cursor+aligned(size)>limit){rc=1;goto done;}
        if(batch) {
            if(pending+aligned(size)>PACK_RUN) {
                if(write_full(out,output,pending,cursor-pending))goto done;
                pending=0;
            }
            memcpy(output+pending,payload,aligned(size));
            pending+=aligned(size);
        } else if(write_full(out,payload,aligned(size),index[i].offset))goto done;
        cursor+=aligned(size);
    }
    if(!compress && ftruncate(out,h.data_offset+h.logical_size)){fail("raw snapshot size failed");goto done;}
    if(cancelled(stop)){rc=2;goto done;}
    if(pending && write_full(out,output,pending,cursor-pending))goto done;
    if(write_full(out,metadata,h.data_offset,0)||fsync(out)) {fail("snapshot commit failed: %s",strerror(errno));goto done;}
    rc=0;
done:
    if(in>=0)close(in);
    if(out>=0){close(out);if(rc)unlink(destination);}
    ZSTD_freeCCtx(codec);
    free(input);free(output);free(encoded);free(metadata);free(old_index);free(old_payload);return rc;
}
int cb_store_pack(const char *source,const char *destination,int compress) {
    return pack_file(source,destination,compress,0,0,NULL);
}
int cb_store_pack_limit(const char *source,const char *destination,int compress,uint64_t limit) {
    return pack_file(source,destination,compress,0,limit,NULL);
}
int cb_store_pack_interruptible(const char *source,const char *destination,int compress,
                                uint64_t limit,unsigned *stop) {
    return pack_file(source,destination,compress,0,limit,stop);
}
int cb_store_repack(const char *source,const char *destination,int compress) {
    return pack_file(source,destination,compress,1,0,NULL);
}

int cb_store_copy(const char *source,const char *destination) {
    int in=-1,out=-1,rc=-1;void *bytes=buffer(BACKGROUND_BATCH);struct stat st;
    struct background_io io={0};
    if(!bytes)return fail("copy allocation failed");
    in=tier_fd(source,O_RDONLY);if(in<0)goto done;
    if(fstat(in,&st)||st.st_size<=0||st.st_size%CB_STORE_ALIGN){fail("invalid packed file size");goto done;}
    out=tier_fd(destination,O_WRONLY|O_CREAT|O_EXCL);if(out<0)goto done;
    for(uint64_t offset=0;offset<(uint64_t)st.st_size;) {
        size_t n=(uint64_t)st.st_size-offset;if(n>BACKGROUND_BATCH)n=BACKGROUND_BATCH;
        if(pace_background(&io,n,NULL,1))goto done;
        if(read_full(in,bytes,n,offset)||write_full(out,bytes,n,offset))goto done;
        offset+=n;
    }
    if(fsync(out)){fail("packed copy commit: %s",strerror(errno));goto done;}
    rc=0;
done:
    if(in>=0)close(in);
    if(out>=0){close(out);if(rc)unlink(destination);}
    free(bytes);return rc;
}

static int attach_fault_window(struct object *o,const char *source);
void *cb_store_open(const char *container) {
    struct object *o=calloc(1,sizeof(*o));void *head=buffer(CB_STORE_ALIGN);
    if(!o||!head) {free(o);free(head);fail("snapshot open allocation failed");return NULL;}
    o->source=tier_fd(container,O_RDONLY);if(o->source<0)goto error;
    if(read_full(o->source,head,CB_STORE_ALIGN,0))goto error;
    struct header h;memcpy(&h,head,sizeof(h));
    if(memcmp(h.magic,CB_MAGIC,8)||h.block_size!=CB_STORE_BLOCK||h.alignment!=CB_STORE_ALIGN
       ||!h.logical_size||h.logical_size%CB_STORE_ALIGN||h.logical_size>(1ULL<<40)
       ||(h.reserved[0]!=1&&h.reserved[0]!=2)||h.blocks!=(h.logical_size+CB_STORE_BLOCK-1)/CB_STORE_BLOCK
       ||h.index_bytes!=aligned(h.blocks*sizeof(struct entry))||h.data_offset!=CB_STORE_ALIGN+h.index_bytes) {
        fail("invalid unified snapshot header");goto error;
    }
    o->index=buffer(h.index_bytes);if(!o->index){fail("index allocation failed");goto error;}
    if(read_full(o->source,o->index,h.index_bytes,CB_STORE_ALIGN))goto error;
    struct stat st;if(fstat(o->source,&st)){fail("snapshot stat failed");goto error;}
    for(uint64_t i=0;i<h.blocks;i++) {
        struct entry *e=&o->index[i];
        uint64_t length=h.logical_size-i*CB_STORE_BLOCK;if(length>CB_STORE_BLOCK)length=CB_STORE_BLOCK;
        if(e->encoding>BLOCK_ZSTD || (e->encoding==BLOCK_ZERO && (e->offset||e->bytes))
            || (e->encoding!=BLOCK_ZERO && (!e->bytes||e->bytes>CB_STORE_BLOCK||e->offset<h.data_offset
                ||e->offset%CB_STORE_ALIGN||e->offset>(uint64_t)st.st_size
                ||aligned(e->bytes)>(uint64_t)st.st_size-e->offset))
            ||(e->encoding==BLOCK_RAW && e->bytes!=length)) {fail("invalid snapshot block index");goto error;}
    }
    o->size=h.logical_size;o->blocks=h.blocks;o->data_offset=h.data_offset;
    if(attach_fault_window(o,container))goto error;
    free(head);return o;
error:free(head);cb_store_close(o);return NULL;
}
/* The host creates an optional bounded per-private-layer trace. Store page
 * offsets, never guest data. Only real demand faults feed future restores. */
/* One attachment marker, 1023 sampled offsets and counters covering ALL
 * populate calls until the host samples the window at VM verification. */
enum { DEMAND_COUNT=1024, DEMAND_NS, DEMAND_READ, PREFETCH_COUNT, PREFETCH_NS,
       PREFETCH_READ, FAULT_WORDS, DEMAND_DECODE=FAULT_WORDS, PREFETCH_DECODE, PACKED_WORDS };
#define FAULT_BYTES (FAULT_WORDS * sizeof(uint64_t))
int cb_fault_window_bytes(void) { return FAULT_BYTES; }
int cb_packed_fault_window_bytes(void) { return PACKED_WORDS*sizeof(uint64_t); }
static size_t trace_size(const struct object *o) {
    return o->raw_source?cb_fault_window_bytes():cb_packed_fault_window_bytes();
}
static uint64_t monotonic_ns(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC,&t);
    return (uint64_t)t.tv_sec*1000000000ULL+t.tv_nsec;
}
void *cb_store_open_raw(const char *source) {
    struct object *o=calloc(1,sizeof(*o));struct stat st;
    if(!o){fail("raw snapshot open allocation failed");return NULL;}
    o->source=-1;
#ifdef CB_BUFFERED_RAW_RESTORE
    /* Matched control: only the private raw demand reader uses the page cache. */
    o->source=open(source,O_RDONLY|O_CLOEXEC|O_NOFOLLOW);
    if(o->source<0){fail("open raw snapshot %s: %s",source,strerror(errno));goto error;}
#else
    o->source=tier_fd(source,O_RDONLY);if(o->source<0)goto error;
#endif
    if(fstat(o->source,&st)||!S_ISREG(st.st_mode)||st.st_size<=0
        ||st.st_size%CB_STORE_ALIGN||(uint64_t)st.st_size>(1ULL<<40)) {
        fail("raw snapshot must be a nonempty 4 KiB aligned regular file");goto error;
    }
    o->size=st.st_size;o->blocks=(o->size+CB_STORE_BLOCK-1)/CB_STORE_BLOCK;
    o->raw_source=1;
    if(attach_fault_window(o,source))goto error;
    return o;
error:cb_store_close(o);return NULL;
}
static int attach_fault_window(struct object *o,const char *source) {
    struct stat st;
    size_t size=trace_size(o);
    char *trace=NULL;
    if(asprintf(&trace,"%s.fault-window",source)<0)return fail("fault trace path");
    int fd=open(trace,O_CLOEXEC|O_NOFOLLOW|O_RDWR);
    int err=errno;
    free(trace);
    if(fd>=0){
        if(fstat(fd,&st)||!S_ISREG(st.st_mode)||st.st_size!=(off_t)size||st.st_nlink!=1){
            close(fd);return fail("invalid snapshot fault window");
        }
        void *buf=mmap(NULL,size,PROT_READ|PROT_WRITE,MAP_SHARED,fd,0);
        close(fd);
        if(buf==MAP_FAILED)return fail("map fault window: %s",strerror(errno));
        o->faults=buf;
        atomic_store(&o->faults[0],1);
    }else if(err!=ENOENT)return fail("open fault window: %s",strerror(err));
    return 0;
}
uint64_t cb_store_size(void *handle){return ((struct object *)handle)->size;}
void cb_store_close(void *handle) {
    struct object *o=handle;if(!o)return;
    if(o->source>=0)close(o->source);
    if(o->faults)munmap(o->faults,trace_size(o));
    free(o->index);free(o);
}
/* Immutable source, no shared decoded cache and no global lock. Each VM owns
 * its anonymous restored pages; the fd pins its source until restore teardown. */
static int read_blocks(struct object *o,uint64_t offset,uint64_t length,void *destination,
                       _Atomic uint64_t *decode_ns) {
    if(!o||offset>o->size||length>o->size-offset)return fail("read outside snapshot");
    unsigned char raw[CB_STORE_BLOCK] __attribute__((aligned(CB_STORE_ALIGN)));
    unsigned char encoded[CB_STORE_BLOCK] __attribute__((aligned(CB_STORE_ALIGN)));
    while(length) {
        uint64_t block=offset/CB_STORE_BLOCK,start=block*CB_STORE_BLOCK;
        size_t bytes=o->size-start;if(bytes>CB_STORE_BLOCK)bytes=CB_STORE_BLOCK;
        if(o->raw_source) {
            /* Sparse holes read as zeroes. The source size, offset, buffer and
             * request length are aligned, so disk-backed reads stay O_DIRECT. */
            if(read_full(o->source,raw,bytes,start))return -1;
        } else {
            struct entry *e=&o->index[block];
            if(e->encoding==BLOCK_ZERO)memset(raw,0,bytes);
            else {
            /* Disk descriptors use O_DIRECT.  Payload offsets and stored
             * extents are 4 KiB aligned; decode only the logical byte count. */
                if(read_full(o->source,encoded,aligned(e->bytes),e->offset))return -1;
                if(e->encoding==BLOCK_RAW)memcpy(raw,encoded,bytes);
                else {
                    uint64_t start_ns=decode_ns?monotonic_ns():0;
                    size_t n=ZSTD_decompress(raw,sizeof(raw),encoded,e->bytes);
                    if(decode_ns)atomic_fetch_add_explicit(decode_ns,monotonic_ns()-start_ns,memory_order_relaxed);
                    if(ZSTD_isError(n)||n!=bytes)return fail("corrupt compressed snapshot block");
                }
            }
            if(checksum(raw,bytes)!=e->checksum)return fail("snapshot block checksum mismatch");
        }
        size_t n=bytes-(offset-start);if(n>length)n=length;
        memcpy(destination,raw+(offset-start),n);
        destination=(char *)destination+n;offset+=n;length-=n;
    }
    return 0;
}
int cb_store_read(void *handle,uint64_t offset,uint64_t length,void *destination) {
    return read_blocks(handle,offset,length,destination,NULL);
}
void *cb_pager_create(void) {
    struct pager *p=calloc(1,sizeof(*p));if(!p){fail("pager allocation failed");return NULL;}
    p->fd=p->stop=-1;
    int code=pthread_mutex_init(&p->fault_lock,NULL);
    if(code){fail("pager mutex: %s",strerror(code));goto error;}
    p->fault_lock_ready=1;
    p->decoded=buffer(CB_STORE_BLOCK);
    if(!p->decoded){fail("pager decode allocation failed");goto error;}
    p->stop=-1;p->fd=syscall(SYS_userfaultfd,O_CLOEXEC|O_NONBLOCK);
    if(p->fd<0){fail("userfaultfd requires host permission: %s",strerror(errno));goto error;}
    struct uffdio_api api={.api=UFFD_API,.features=0};
    if(ioctl(p->fd,UFFDIO_API,&api)){fail("UFFD anonymous missing pages are required: %s",strerror(errno));goto error;}
    p->stop=eventfd(0,EFD_CLOEXEC|EFD_NONBLOCK);if(p->stop<0){fail("pager eventfd failed");goto error;}
    return p;
error:cb_pager_close(p);return NULL;
}
int cb_pager_map(void *pager,void *object,void *address,uint64_t offset,uint64_t length) {
    struct pager *p=pager;struct object *o=object;
    if(p->registered||p->fd<0||!length||length>UINTPTR_MAX-(uintptr_t)address
        ||(uintptr_t)address%4096||offset%4096||length%4096
        ||offset>o->size||length>o->size-offset)return fail("invalid pager mapping");
    if(p->count==p->capacity){size_t n=p->capacity?p->capacity*2:32;void *maps=realloc(p->maps,n*sizeof(*p->maps));
        if(!maps)return fail("pager map allocation failed");
        p->maps=maps;p->capacity=n;}
    p->maps[p->count++]=(struct mapping){.object=o,.address=(uintptr_t)address,.offset=offset,.length=length};return 0;
}
static int by_address(const void *a,const void *b) {
    uintptr_t x=((const struct mapping *)a)->address,y=((const struct mapping *)b)->address;
    return (x>y)-(x<y);
}
/* Restore::map installs only private RW anonymous ranges on this UFFD.
 * Base mappings and gaps have no entries. Seal before the first prefetch
 * (or start if none), while the guest is still stopped. Only kernel coverage
 * is coalesced: populate and first_mapping still use the original sources. */
static int register_mappings(struct pager *p) {
    if(p->fd<0)return fail("pager registration failed");
    if(p->registered)return 0;
    if(p->count>1)qsort(p->maps,p->count,sizeof(*p->maps),by_address);
    for(size_t i=1;i<p->count;i++){
        if(p->maps[i-1].address+p->maps[i-1].length>p->maps[i].address)
            return fail("overlapping pager mappings");
    }
    for(size_t i=0;i<p->count;){
        uintptr_t start=p->maps[i].address,end=start;
        do {
            end+=p->maps[i++].length;
        } while(i<p->count && p->maps[i].address==end);
        struct uffdio_register r={.range={.start=start,.len=end-start},.mode=UFFDIO_REGISTER_MODE_MISSING};
        if(ioctl(p->fd,UFFDIO_REGISTER,&r)){
            int error=errno;
            /* This pager owns the only descriptor. Closing it unregisters
             * earlier runs and prevents a retry with partial coverage. */
            close(p->fd);p->fd=-1;
            return fail("UFFD register anonymous memory: %s",strerror(error));
        }
    }
    p->registered=1;
    return 0;
}
/* Effective private mappings are disjoint. Find the first range ending
 * after address, including when the submitted prefetch starts in a gap. */
static size_t first_mapping(struct pager *p,uintptr_t address) {
    size_t lo=0,hi=p->count;
    while(lo<hi){
        size_t mid=lo+(hi-lo)/2;
        if(p->maps[mid].address+p->maps[mid].length<=address)lo=mid+1;
        else hi=mid;
    }
    return lo;
}
static int discarded_page(struct mapping *m,uint64_t offset) {
    uint64_t page=(offset-m->offset)/4096;
    return m->discarded && (m->discarded[page/8] & (1u << (page%8)));
}

int cb_pager_discard(void *handle,void *address,uint64_t length) {
    struct pager *p=handle;uintptr_t start=(uintptr_t)address;
    if(!p->running||!length||start%4096||length%4096||length>UINTPTR_MAX-start)
        return fail("discard requires a running pager and aligned private pages");
    uintptr_t end=start+length;
    pthread_mutex_lock(&p->fault_lock);
    int result=-1;
    size_t first=first_mapping(p,start),last=first;
    uintptr_t cursor=start;
    /* Validate the complete range before touching memory. Guest RAM can
       include template mappings and holes which this pager does not own. */
    while(cursor<end) {
        if(last==p->count||p->maps[last].address>cursor) {
            fail("discard outside private snapshot mappings");goto done;
        }
        struct mapping *m=&p->maps[last++];
        cursor=m->address+m->length;
    }
    for(size_t i=first;i<last;i++) {
        struct mapping *m=&p->maps[i];
        if(!m->discarded) {
            m->discarded=calloc((m->length/4096+7)/8,1);
            if(!m->discarded){fail("discard bitmap allocation failed");goto done;}
        }
    }
    /* Serialize with UFFD copies, including 64 KiB neighbour fills. These
       bits override the source only on missing pages: later guest writes
       remain present and must never be overwritten by another fault. */
    for(size_t i=first;i<last;i++) {
        struct mapping *m=&p->maps[i];
        uintptr_t a=start>m->address?start:m->address;
        uintptr_t b=end<m->address+m->length?end:m->address+m->length;
        for(uint64_t page=(a-m->address)/4096;page<(b-m->address)/4096;page++)
            m->discarded[page/8]|=1u << (page%8);
    }
    if(madvise(address,length,MADV_DONTNEED)) {
        fail("discard private pages: %s",strerror(errno));goto done;
    }
    result=0;
done:
    pthread_mutex_unlock(&p->fault_lock);
    return result;
}

static int fill_missing(struct pager *p,uintptr_t address,const void *source,uint64_t length,int zero) {
    uint64_t cursor=0;
    if(length>4096) {
        int code;int64_t copied;
        if(zero) {
            struct uffdio_zeropage range={.range={.start=address,.len=length}};
            code=ioctl(p->fd,UFFDIO_ZEROPAGE,&range);copied=range.zeropage;
        }else {
            struct uffdio_copy range={.dst=address,.src=(uintptr_t)source,.len=length};
            code=ioctl(p->fd,UFFDIO_COPY,&range);copied=range.copy;
        }
        if(!code)return 0;
        if(errno!=EEXIST && errno!=EAGAIN)return fail("userfault range fill failed: %s",strerror(errno));
        if(copied>0)cursor=copied;
    }
    for(;cursor<length;cursor+=4096) {
        int code;
        if(zero) {
            struct uffdio_zeropage page={.range={.start=address+cursor,.len=4096}};
            code=ioctl(p->fd,UFFDIO_ZEROPAGE,&page);
        }else {
            struct uffdio_copy page={.dst=address+cursor,.src=(uintptr_t)source+cursor,.len=4096};
            code=ioctl(p->fd,UFFDIO_COPY,&page);
        }
        if(code && errno!=EEXIST)return fail("userfault page fill failed: %s",strerror(errno));
    }
    return 0;
}
/* Fill only the effective lineage range. A 64 KiB decode must never overwrite
 * an adjacent range belonging to a newer delta, or an already modified page. */
static int populate_locked(struct pager *p,struct mapping *m,uintptr_t address,uintptr_t end,int exact) {
    _Atomic uint64_t *metrics=m->object->faults;
    uint64_t start=metrics?monotonic_ns():0;
    uint64_t offset=m->offset+address-m->address;
    uint64_t block=offset/CB_STORE_BLOCK*CB_STORE_BLOCK;
    uint64_t first=block;
    uint64_t last=first+CB_STORE_BLOCK;
    if(exact) {
        first=offset;
        uint64_t stop=m->offset+end-m->address;
        if(last>stop)last=stop;
    }
    if(first<m->offset)first=m->offset;
    if(last>m->offset+m->length)last=m->offset+m->length;
    int needs_source=0;
    for(uint64_t at=first;at<last;at+=4096)
        if(!discarded_page(m,at)){needs_source=1;break;}
    if(needs_source && (p->decoded_object!=m->object || p->decoded_offset!=block)) {
        uint64_t bytes=m->object->size-block;if(bytes>CB_STORE_BLOCK)bytes=CB_STORE_BLOCK;
        _Atomic uint64_t *decode=metrics&&!m->object->raw_source?
            &metrics[exact?PREFETCH_DECODE:DEMAND_DECODE]:NULL;
        if(read_blocks(m->object,block,bytes,p->decoded,decode))return -1;
        if(metrics) {
            /* Count aligned payload reads. A zero block has no payload. */
            if(!m->object->raw_source)bytes=aligned(m->object->index[block/CB_STORE_BLOCK].bytes);
            atomic_fetch_add_explicit(&metrics[exact?PREFETCH_READ:DEMAND_READ],bytes,memory_order_relaxed);
        }
        p->decoded_object=m->object;p->decoded_offset=block;
    }
    for(uint64_t cursor=first;cursor<last;) {
        int zero=!!discarded_page(m,cursor);
        uint64_t stop=cursor+4096;
        if(!m->discarded)stop=last;
        else while(stop<last && !!discarded_page(m,stop)==zero)stop+=4096;
        if(fill_missing(p,m->address+cursor-m->offset,p->decoded+cursor-block,stop-cursor,zero))return -1;
        cursor=stop;
    }
    if(metrics) {
        atomic_fetch_add_explicit(&metrics[exact?PREFETCH_COUNT:DEMAND_COUNT],1,memory_order_relaxed);
        atomic_fetch_add_explicit(&metrics[exact?PREFETCH_NS:DEMAND_NS],monotonic_ns()-start,memory_order_relaxed);
    }
    return 0;
}
static int populate(struct pager *p,struct mapping *m,uintptr_t address,uintptr_t end,int exact) {
    pthread_mutex_lock(&p->fault_lock);
    int result=populate_locked(p,m,address,end,exact);
    pthread_mutex_unlock(&p->fault_lock);
    return result;
}
int cb_pager_prefetch(void *handle,void *address,uint64_t length) {
    struct pager *p=handle;uintptr_t start=(uintptr_t)address;
    if(p->running||start%4096||length%4096||length>UINTPTR_MAX-start)
        return fail("invalid prefetch range or pager already started");
    if(register_mappings(p))return -1;
    for(size_t i=first_mapping(p,start);i<p->count&&p->maps[i].address<start+length;i++) {
        struct mapping *m=&p->maps[i];
        uintptr_t first=start>m->address?start:m->address;
        uintptr_t last=start+length<m->address+m->length?start+length:m->address+m->length;
        while(first<last) {
            if(populate(p,m,first,last,1))return -1;
            uint64_t step=CB_STORE_BLOCK-(m->offset+first-m->address)%CB_STORE_BLOCK;
            first+=step;
        }
    }
    return 0;
}
static void *pager_main(void *handle) {
    struct pager *p=handle;struct pollfd fds[2]={{.fd=p->fd,.events=POLLIN},{.fd=p->stop,.events=POLLIN}};
    for(;;){
        int polled=poll(fds,2,-1);if(polled<0&&errno==EINTR)continue;
        if(polled<0)goto fatal;
        if(fds[1].revents)return NULL;
        struct uffd_msg msg;ssize_t got=read(p->fd,&msg,sizeof(msg));
        if(got<0&&(errno==EAGAIN||errno==EINTR))continue;
        if(got!=sizeof(msg)||msg.event!=UFFD_EVENT_PAGEFAULT){fail("invalid userfault event");goto fatal;}
        uintptr_t address=msg.arg.pagefault.address & ~(uintptr_t)4095;
        size_t i=first_mapping(p,address);
        if(i>=p->count||address<p->maps[i].address){fail("userfault address outside snapshot mappings");goto fatal;}
        struct mapping *m=&p->maps[i];
        if(populate(p,m,address,0,0))goto fatal;
        struct object *o=m->object;
        if(o->faults&&o->recorded+1<DEMAND_COUNT)
            atomic_store_explicit(&o->faults[++o->recorded],m->offset+(address-m->address)+1,memory_order_relaxed);
        struct uffdio_range range={.start=address,.len=4096};
        if(ioctl(p->fd,UFFDIO_WAKE,&range)){fail("userfault wake failed: %s",strerror(errno));goto fatal;}
    }
fatal:
    /* Never turn missing/corrupt data into zero pages or leave KVM hanging. */
    dprintf(STDERR_FILENO,"CLAWBOX_SNAPSHOT_FATAL: %s\n",cb_store_error());_exit(70);
}
int cb_pager_start(void *handle) {
    struct pager *p=handle;if(p->running)return fail("pager already running");
    if(register_mappings(p))return -1;
    int code=pthread_create(&p->thread,NULL,pager_main,p);if(code)return fail("pager thread: %s",strerror(code));
    p->running=1;return 0;
}
void cb_pager_close(void *handle) {
    struct pager *p=handle;if(!p)return;
    if(p->running){
        uint64_t one=1;ssize_t written;
        do {written=write(p->stop,&one,sizeof(one));} while(written<0 && errno==EINTR);
        if(written!=sizeof(one)) abort();
        pthread_join(p->thread,NULL);
    }
    if(p->fd>=0)close(p->fd);
    if(p->stop>=0)close(p->stop);
    for(size_t i=0;i<p->count;i++)free(p->maps[i].discarded);
    if(p->fault_lock_ready)pthread_mutex_destroy(&p->fault_lock);
    free(p->decoded);free(p->maps);free(p);
}

#ifdef CB_STORE_MAIN
int main(int argc,char **argv) {
    if(argc==5&&!strcmp(argv[1],"pack")&&(!strcmp(argv[2],"raw")||!strcmp(argv[2],"zstd"))) {
        if(cb_store_pack(argv[3],argv[4],!strcmp(argv[2],"zstd"))) {fprintf(stderr,"%s\n",cb_store_error());return 1;}
        struct stat st;if(stat(argv[4],&st))return 1;
        printf("{\"format\":\"CBSNAP01\",\"block_bytes\":%u,\"allocated_bytes\":%" PRIu64 "}\n",CB_STORE_BLOCK,(uint64_t)st.st_blocks*512);return 0;
    }
    fprintf(stderr,"usage: %s pack raw|zstd INPUT OUTPUT\n",argv[0]);return 2;
}
#endif
