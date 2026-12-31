#define _GNU_SOURCE
#include "snapshot_store.h"
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <linux/userfaultfd.h>
#include <pthread.h>
#include <poll.h>
#include <sched.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/eventfd.h>
#include <sys/file.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/resource.h>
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
typedef struct ZSTD_DCtx_s ZSTD_DCtx;
ZSTD_DCtx *ZSTD_createDCtx(void);
size_t ZSTD_freeDCtx(ZSTD_DCtx *);
size_t ZSTD_decompressDCtx(ZSTD_DCtx *, void *, size_t, const void *, size_t);
unsigned ZSTD_isError(size_t);
long numa_move_pages(int, unsigned long, void **, const int *, int *, int);

#define CB_MAGIC "CBSNAP01"
#define TMPFS_MAGIC 0x01021994
#ifndef CB_STORE_ZSTD_LEVEL
#define CB_STORE_ZSTD_LEVEL 1
#endif
enum { BLOCK_ZERO, BLOCK_RAW, BLOCK_ZSTD };
struct header {
    char magic[8];
    uint64_t logical_size, blocks, index_bytes, data_offset;
    uint32_t block_size, alignment;
    uint64_t reserved[2];
};
struct entry { uint64_t offset, checksum; uint32_t bytes, encoding; };
enum { QOS_SLOTS=256, QOS_PID_BITS=22, QOS_TTL_MS=2000 };
struct pressure_board {
    char magic[8];
    _Atomic uint64_t yields, slots[QOS_SLOTS];
};
struct demand_lease { _Atomic uint64_t *slot; uint64_t token; };
static atomic_uint local_demand;
static uint64_t monotonic_ns(void);
struct object {
    int source;
    int disk;
    struct pressure_board *pressure;
    uint64_t size, blocks, data_offset;
    struct entry *index;
    int raw_source;
    _Atomic uint64_t *faults;
    _Atomic uint64_t *profile, *seen;
    _Atomic size_t recorded;
};
#ifndef CB_PAGER_CACHE_BLOCKS
#define CB_PAGER_CACHE_BLOCKS 64
#endif
enum { CACHE_LIMIT=128, RAW_CLUSTER=CB_STORE_BLOCK/2, FAULT_BATCH=16, PREFETCH_QUIET_NS=500000 };
_Static_assert(CB_PAGER_CACHE_BLOCKS>=1 && CB_PAGER_CACHE_BLOCKS<=CACHE_LIMIT,
               "CB_PAGER_CACHE_BLOCKS must be in 1..128");
struct mapping {
    struct object *object;
    uintptr_t address;
    uint64_t offset, length;
    uint16_t raw_start, raw_len;
};
struct cache_slot {
    struct object *object;
    uint64_t block;
    uint32_t valid_start, valid_len;
    unsigned referenced;
};
struct prefetch_job {
    struct mapping *map;
    uint64_t block;
    unsigned pages;
    atomic_int served;
};
struct prefetch_engine {
    pthread_mutex_t lock;
    pthread_cond_t changed;
    pthread_t worker;
    int started, armed, busy, loading, promoted;
    uint64_t quiet_until;
    struct prefetch_job *jobs, **index;
    size_t count, capacity;
    struct object *source;
    uint64_t block;
    unsigned char *scratch;
    ZSTD_DCtx *decoder;
    uintptr_t *pending;
    size_t pending_count, pending_capacity;
    struct cb_prefetch_stats_v1 stats;
};
struct pager {
    int fd, stop, running;
    pthread_t thread;
    struct mapping *maps;
    size_t count, capacity;
    int registered;
    atomic_int stopping;
    struct cache_slot slots[CACHE_LIMIT];
    unsigned cache_blocks, hand, recent;
    uint64_t hits, misses;
    unsigned char *decoded;
    ZSTD_DCtx *decoder;
    struct prefetch_engine *engine;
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
        if(done<bytes && done%CB_STORE_ALIGN)return fail("unaligned short snapshot read");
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
#define BACKGROUND_BATCH (1024U*1024U)
static struct pressure_board *map_pressure(void) {
    const char *path=getenv("CB_STORE_QOS_SHM_PATH");
    if(!path || path[0]!='/')return NULL;
    int fd=open(path,O_CLOEXEC|O_NOFOLLOW|O_RDWR|O_CREAT|O_NONBLOCK,0600);
    if(fd<0)return NULL;
    struct pressure_board *board=NULL;
    struct stat st;
    if(fstat(fd,&st)||!S_ISREG(st.st_mode)||st.st_nlink!=1)goto done;
    if(!st.st_size){
        for(unsigned attempt=0;flock(fd,LOCK_EX|LOCK_NB);attempt++){
            if(errno!=EWOULDBLOCK || attempt>=8)goto done;
            nanosleep(&(struct timespec){.tv_nsec=100000},NULL);
        }
        if(fstat(fd,&st))goto done;
        if(!st.st_size){
            struct pressure_board empty={.magic="CBQOS001"};
            if(pwrite(fd,&empty,sizeof(empty),0)!=(ssize_t)sizeof(empty))goto done;
            st.st_size=sizeof(empty);
        }
    }
    if(st.st_size!=(off_t)sizeof(*board))goto done;
    board=mmap(NULL,sizeof(*board),PROT_READ|PROT_WRITE,MAP_SHARED,fd,0);
    if(board==MAP_FAILED)board=NULL;
    else if(memcmp(board->magic,"CBQOS001",8)||!atomic_is_lock_free(board->slots)){
        munmap(board,sizeof(*board));board=NULL;
    }
done:
    close(fd);
    return board;
}
static int lease_live(uint64_t token,uint64_t now) {
    uint64_t stamp=token>>QOS_PID_BITS;
    return token && stamp<=now && now-stamp<QOS_TTL_MS;
}
static struct demand_lease demand_begin(struct pressure_board *board) {
    if(board){
        uint64_t now=monotonic_ns()/1000000, pid=(unsigned)getpid();
        uint64_t token=(now<<QOS_PID_BITS)|pid;
        for(unsigned probe=0;probe<QOS_SLOTS;probe++){
            _Atomic uint64_t *slot=&board->slots[(pid+probe)%QOS_SLOTS];
            uint64_t old=atomic_load_explicit(slot,memory_order_relaxed);
            uint64_t stamp=old>>QOS_PID_BITS;
            if(old && stamp+QOS_TTL_MS>now && stamp<=now+QOS_TTL_MS)continue;
            if(atomic_compare_exchange_strong(slot,&old,token))
                return (struct demand_lease){slot,token};
        }
    }
    atomic_fetch_add(&local_demand,1);
    return (struct demand_lease){0};
}
static void demand_end(struct demand_lease lease) {
    if(lease.slot)atomic_compare_exchange_strong(lease.slot,&lease.token,0);
    else atomic_fetch_sub(&local_demand,1);
}
static unsigned demand_pressure(struct pressure_board *board) {
    unsigned active=atomic_load_explicit(&local_demand,memory_order_relaxed);
    if(board){
        uint64_t now=monotonic_ns()/1000000;
        for(unsigned index=0;index<QOS_SLOTS && active<4;index++)
            active+=lease_live(atomic_load_explicit(&board->slots[index],memory_order_relaxed),now);
    }
    return active;
}
struct background_io { size_t credit; unsigned pressure; int disk; struct pressure_board *board; };
static unsigned foreground_pressure(struct background_io *io) {
    unsigned active=atomic_load_explicit(&foreground_operations,memory_order_acquire);
    if(io->disk && demand_pressure(io->board))return 4;
    return active>4?4:active;
}
static size_t background_batch(unsigned pressure) {
    return BACKGROUND_BATCH/(pressure>2?4:pressure>1?2:1);
}
static int pace_background(struct background_io *io,size_t bytes,unsigned *stop,int copy) {
    if(cancelled(stop))return 2;
    if(io->disk && demand_pressure(io->board)){
        if(io->board)atomic_fetch_add_explicit(&io->board->yields,1,memory_order_relaxed);
        const struct timespec tick={.tv_nsec=250000};
        for(unsigned ticks=copy?4:32;ticks && !cancelled(stop);ticks--){
            nanosleep(&tick,NULL);
            if(!demand_pressure(io->board))break;
        }
        if(cancelled(stop))return 2;
    }
    unsigned active=atomic_load_explicit(&foreground_operations,memory_order_acquire);
    if(active>4)active=4;
    if(!active){io->credit=0;io->pressure=0;return 0;}
    if(!io->disk) {
        if(bytes>io->credit) {
            sched_yield();
            io->credit=BACKGROUND_BATCH;
        }
        io->credit-=bytes;
        return cancelled(stop)?2:0;
    }
    if(active>io->pressure)io->credit=0;
    if(bytes<=io->credit){io->credit-=bytes;return 0;}
    /* Leave short foreground bursts alone. Copies read already compressed
     * data and must finish close to next use, so give them a shorter yield. */
    unsigned us=copy?125*active:(io->pressure?4000*active:64000);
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
    io->pressure=foreground_pressure(io);
    size_t batch=background_batch(io->pressure);
    io->credit=io->pressure && bytes<batch?batch-bytes:0;
    return cancelled(stop)?2:0;
}
/* Snapshot objects in tmpfs are the explicitly budgeted memory tiers.  Every
 * disk-backed private object bypasses the host page cache so COLD cannot turn
 * into an unaccounted DRAM tier.  Open first because a new destination has no
 * inode to inspect; Linux permits O_DIRECT to be enabled with F_SETFL. */
static int tier_fd(const char *path,int flags,struct background_io *io) {
    int fd=open(path,flags|O_CLOEXEC|O_NOFOLLOW,0600);
    if(fd<0) return fail("open %s: %s",path,strerror(errno));
    struct statfs fs;
    if(fstatfs(fd,&fs)) {int error=errno;close(fd);errno=error;return fail("statfs %s: %s",path,strerror(errno));}
    if(fs.f_type!=TMPFS_MAGIC) {
        if(io)io->disk=1;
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
static int check_destination(int fd) {
    struct stat info;
    if(fstat(fd,&info))return fail("stat snapshot destination: %s",strerror(errno));
    return info.st_nlink?0:fail("snapshot move cancelled");
}
static int pack_file(const char *source,const char *destination,int compress,int repack,uint64_t limit,
                     unsigned *stop,int level,int tiered) {
    if(tiered && (level < -3 || level > 9))return fail("invalid snapshot compression level");
    int in=-1,out=-1,rc=-1; void *raw=NULL,*encoded=NULL,*metadata=NULL;
    const int batch=compress && !repack;
    const int interruptible_move=repack && (getenv("CB_STORE_QOS_SHM_PATH") || getenv("CB_STORE_QOS"));
    char *input=NULL,*output=NULL;
    uint64_t input_start=0,input_end=0;
    size_t pending=0;
    ZSTD_CCtx *codec=NULL;
    struct entry *old_index=NULL; void *old_payload=NULL;
    struct stat stat; struct header h={0};
    struct background_io io={0};
    in=tier_fd(source,O_RDONLY,&io); if(in<0) goto done;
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
    out=tier_fd(destination,O_RDWR|O_CREAT|O_EXCL,&io);if(out<0) goto done;
    if(io.disk)io.board=map_pressure();
    uint64_t cursor=h.data_offset;
    memset(raw,0,CB_STORE_BLOCK);
    uint64_t zero_hash=checksum(raw,CB_STORE_BLOCK);
    size_t tail=h.logical_size%CB_STORE_BLOCK;
    uint64_t tail_zero_hash=tail?checksum(raw,tail):zero_hash;
    for(uint64_t i=0;i<h.blocks;i++) {
        if(cancelled(stop)){rc=2;goto done;}
        if(interruptible_move && !(i%16) && check_destination(out))goto done;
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
                uint64_t end=data<0?h.blocks:(uint64_t)data/CB_STORE_BLOCK;
                if(end>h.blocks)end=h.blocks;
                for(;i<end;i++) {
                    if(cancelled(stop)){rc=2;goto done;}
                    index[i].checksum=(i+1==h.blocks)?tail_zero_hash:zero_hash;
                }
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
                unsigned pressure=io.disk?foreground_pressure(&io):0;
                size_t run=pressure>2?CB_STORE_BLOCK:pressure==2?2*CB_STORE_BLOCK:PACK_RUN;
                if(input_end>start+run)input_end=start+run;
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
            size=ZSTD_compressCCtx(codec,encoded,aligned(ZSTD_compressBound(CB_STORE_BLOCK)),
                                   raw,length,level);
            if(ZSTD_isError(size)) {fail("Zstd compression failed");goto done;}
            if(aligned(size)<length && (!tiered || aligned(size)<=length-length/8)) {
                payload=encoded;index[i].encoding=BLOCK_ZSTD;memset((char *)encoded+size,0,aligned(size)-size);
            }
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
    if(io.board)munmap(io.board,sizeof(*io.board));
    ZSTD_freeCCtx(codec);
    free(input);free(output);free(encoded);free(metadata);free(old_index);free(old_payload);return rc;
}
int cb_store_pack(const char *source,const char *destination,int compress) {
    return pack_file(source,destination,compress,0,0,NULL,CB_STORE_ZSTD_LEVEL,0);
}
int cb_store_pack_limit(const char *source,const char *destination,int compress,uint64_t limit) {
    return pack_file(source,destination,compress,0,limit,NULL,CB_STORE_ZSTD_LEVEL,0);
}
int cb_store_pack_interruptible(const char *source,const char *destination,int compress,
                                uint64_t limit,unsigned *stop) {
    return pack_file(source,destination,compress,0,limit,stop,CB_STORE_ZSTD_LEVEL,0);
}
int cb_store_repack(const char *source,const char *destination,int compress) {
    return pack_file(source,destination,compress,1,0,NULL,CB_STORE_ZSTD_LEVEL,0);
}
int cb_store_pack_level_v1(const char *source,const char *destination,int level,uint64_t limit,unsigned *stop) {
    return pack_file(source,destination,level!=0,0,limit,stop,level,1);
}
int cb_store_repack_level_v1(const char *source,const char *destination,int level,uint64_t limit) {
    return pack_file(source,destination,level!=0,1,limit,NULL,level,1);
}

int cb_store_copy(const char *source,const char *destination) {
    int in=-1,out=-1,rc=-1;void *bytes=buffer(BACKGROUND_BATCH);struct stat st;
    struct background_io io={0};
    const int interruptible_move=getenv("CB_STORE_QOS_SHM_PATH") || getenv("CB_STORE_QOS");
    if(!bytes)return fail("copy allocation failed");
    in=tier_fd(source,O_RDONLY,&io);if(in<0)goto done;
    if(fstat(in,&st)||st.st_size<=0||st.st_size%CB_STORE_ALIGN){fail("invalid packed file size");goto done;}
    out=tier_fd(destination,O_WRONLY|O_CREAT|O_EXCL,&io);if(out<0)goto done;
    if(io.disk)io.board=map_pressure();
    for(uint64_t offset=0;offset<(uint64_t)st.st_size;) {
        size_t batch=io.disk?background_batch(foreground_pressure(&io)):BACKGROUND_BATCH;
        size_t n=(uint64_t)st.st_size-offset;if(n>batch)n=batch;
        if(pace_background(&io,n,NULL,1))goto done;
        if(interruptible_move && check_destination(out))goto done;
        if(read_full(in,bytes,n,offset)||write_full(out,bytes,n,offset))goto done;
        offset+=n;
    }
    if(fsync(out)){fail("packed copy commit: %s",strerror(errno));goto done;}
    rc=0;
done:
    if(in>=0)close(in);
    if(out>=0){close(out);if(rc)unlink(destination);}
    if(io.board)munmap(io.board,sizeof(*io.board));
    free(bytes);return rc;
}

static int attach_fault_window(struct object *o,const char *source);
void *cb_store_open(const char *container) {
    struct object *o=calloc(1,sizeof(*o));void *head=buffer(CB_STORE_ALIGN);
    if(!o||!head) {free(o);free(head);fail("snapshot open allocation failed");return NULL;}
    o->source=tier_fd(container,O_RDONLY,NULL);if(o->source<0)goto error;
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
 * populate calls over the lifetime of this object. */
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
static int attach_profile(struct object *object,const char *source) {
    char *path=NULL;
    if(asprintf(&path,"%s%s",source,CB_FAULT_PROFILE_V1_SUFFIX)<0)return fail("fault profile path");
    int fd=open(path,O_CLOEXEC|O_NOFOLLOW|O_RDWR);
    int err=errno;
    free(path);
    if(fd<0)return err==ENOENT?0:fail("open fault profile: %s",strerror(err));
    struct stat st;
    size_t bytes=CB_PROFILE_WORDS*sizeof(uint64_t);
    if(fstat(fd,&st)||!S_ISREG(st.st_mode)||st.st_size!=(off_t)bytes||st.st_nlink!=1){
        close(fd);return fail("invalid snapshot fault profile");
    }
    void *profile=mmap(NULL,bytes,PROT_READ|PROT_WRITE,MAP_SHARED,fd,0);
    close(fd);
    if(profile==MAP_FAILED)return fail("map fault profile: %s",strerror(errno));
    object->profile=profile;
    object->seen=calloc(2*((object->blocks+63)/64),sizeof(*object->seen));
    if(!object->seen)return fail("fault bitmap allocation failed");
    atomic_store(&object->profile[CB_PROFILE_ATTACHED],1);
    return 0;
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
    o->source=tier_fd(source,O_RDONLY,NULL);if(o->source<0)goto error;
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
    struct statfs fs;
    o->disk=!fstatfs(o->source,&fs) && fs.f_type!=TMPFS_MAGIC;
    if(o->disk)o->pressure=map_pressure();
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
        if(attach_profile(o,source))return -1;
        atomic_init(&o->recorded,0);
        atomic_store(&o->faults[0],1);
    }else if(err!=ENOENT)return fail("open fault window: %s",strerror(err));
    return 0;
}
uint64_t cb_store_size(void *handle){return ((struct object *)handle)->size;}
void cb_store_close(void *handle) {
    struct object *o=handle;if(!o)return;
    if(o->source>=0)close(o->source);
    if(o->pressure)munmap(o->pressure,sizeof(*o->pressure));
    if(o->faults)munmap(o->faults,trace_size(o));
    if(o->profile)munmap(o->profile,CB_PROFILE_WORDS*sizeof(uint64_t));
    free(o->seen);
    free(o->index);free(o);
}
/* Immutable source, no shared decoded cache and no global lock. Each VM owns
 * its anonymous restored pages; the fd pins its source until restore teardown. */
static int payload_read(struct object *object,void *data,size_t bytes,uint64_t offset,
                        _Atomic uint64_t *profile,int demand) {
    uint64_t start=profile?monotonic_ns():0;
    struct demand_lease lease={0};
    if(demand && object->disk)lease=demand_begin(object->pressure);
    int result=read_full(object->source,data,bytes,offset);
    if(demand && object->disk)demand_end(lease);
    if(profile)atomic_fetch_add_explicit(&profile[CB_PROFILE_IO_NS],monotonic_ns()-start,memory_order_relaxed);
    return result;
}
static void yield_before_decode(struct prefetch_engine *engine,struct pressure_board *board) {
    for(;;){
        pthread_mutex_lock(&engine->lock);
        int promoted=engine->promoted || engine->stats.state!=CB_PREFETCH_RUNNING;
        int busy=engine->busy;
        pthread_mutex_unlock(&engine->lock);
        if(promoted || (!busy && !demand_pressure(board)))return;
        nanosleep(&(struct timespec){.tv_nsec=100000},NULL);
    }
}
static int unpack_block(struct object *object,uint64_t block,unsigned char *raw,size_t bytes,
                        ZSTD_DCtx *decoder,_Atomic uint64_t *decode_ns,_Atomic uint64_t *profile,int demand,
                        struct prefetch_engine *engine) {
    const struct entry *entry=&object->index[block];
    if(entry->encoding==BLOCK_ZERO)memset(raw,0,bytes);
    else if(entry->encoding==BLOCK_RAW) {
        if(payload_read(object,raw,bytes,entry->offset,profile,demand))return -1;
    } else {
        _Alignas(CB_STORE_ALIGN) unsigned char encoded[CB_STORE_BLOCK];
        if(payload_read(object,encoded,aligned(entry->bytes),entry->offset,profile,demand))return -1;
        if(engine)yield_before_decode(engine,object->pressure);
        uint64_t start_ns=decode_ns?monotonic_ns():0;
        size_t result=decoder?ZSTD_decompressDCtx(decoder,raw,bytes,encoded,entry->bytes):
                              ZSTD_decompress(raw,bytes,encoded,entry->bytes);
        if(decode_ns)atomic_fetch_add_explicit(decode_ns,monotonic_ns()-start_ns,memory_order_relaxed);
        if(ZSTD_isError(result)||result!=bytes)return fail("corrupt compressed snapshot block");
    }
    if(checksum(raw,bytes)!=entry->checksum)return fail("snapshot block checksum mismatch");
    return 0;
}
int cb_store_read(void *handle,uint64_t offset,uint64_t length,void *destination) {
    struct object *o=handle;
    if(!o||offset>o->size||length>o->size-offset)return fail("read outside snapshot");
    _Alignas(CB_STORE_ALIGN) unsigned char raw[CB_STORE_BLOCK];
    while(length) {
        uint64_t block=offset/CB_STORE_BLOCK,start=block*CB_STORE_BLOCK;
        size_t bytes=o->size-start;if(bytes>CB_STORE_BLOCK)bytes=CB_STORE_BLOCK;
        if(o->raw_source) {
            /* Sparse holes read as zeroes. The source size, offset, buffer and
             * request length are aligned, so disk-backed reads stay O_DIRECT. */
            if(read_full(o->source,raw,bytes,start))return -1;
        } else if(unpack_block(o,block,raw,bytes,NULL,NULL,NULL,0,NULL))return -1;
        size_t n=bytes-(offset-start);if(n>length)n=length;
        memcpy(destination,raw+(offset-start),n);
        destination=(char *)destination+n;offset+=n;length-=n;
    }
    return 0;
}
static unsigned cache_blocks(void) {
    const char *value=getenv("CB_PAGER_CACHE_BLOCKS");
    if(!value || !*value)return CB_PAGER_CACHE_BLOCKS;
    unsigned count=0;
    for(;*value;value++){
        if(*value<'0' || *value>'9')return CB_PAGER_CACHE_BLOCKS;
        count=count*10+(*value-'0');
        if(count>CACHE_LIMIT)return CB_PAGER_CACHE_BLOCKS;
    }
    return count?count:CB_PAGER_CACHE_BLOCKS;
}
void *cb_pager_create(void) {
    struct pager *p=calloc(1,sizeof(*p));if(!p){fail("pager allocation failed");return NULL;}
    p->fd=p->stop=-1;
    atomic_init(&p->stopping,0);
    p->cache_blocks=cache_blocks();
    p->decoded=buffer(p->cache_blocks*CB_STORE_BLOCK);
    p->decoder=ZSTD_createDCtx();
    if(!p->decoded||!p->decoder){fail("pager decode allocation failed");goto error;}
    p->fd=syscall(SYS_userfaultfd,O_CLOEXEC|O_NONBLOCK);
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
static int by_source(const void *left,const void *right) {
    const struct mapping *lhs=left,*rhs=right;
    if(lhs->object!=rhs->object)return (uintptr_t)lhs->object<(uintptr_t)rhs->object?-1:1;
    return (lhs->offset>rhs->offset)-(lhs->offset<rhs->offset);
}
static void plan_raw_reads(struct pager *pager) {
    struct mapping *maps=pager->maps;
    size_t count=pager->count,first=0;
    while(first<count && (!maps[first].object->raw_source || maps[first].length>RAW_CLUSTER))first++;
    if(first==count)return;
    qsort(maps,count,sizeof(*maps),by_source);
    for(first=0;first<count;){
        struct object *object=maps[first].object;
        uint64_t start=maps[first].offset,block=start-start%CB_STORE_BLOCK;
        uint64_t end=start+maps[first].length;
        size_t next=first+1;
        while(object->raw_source && next<count && maps[next].object==object &&
              maps[next].offset<=end+2*CB_STORE_ALIGN){
            uint64_t stop=maps[next].offset+maps[next].length;
            if(end>stop)stop=end;
            if(stop>block+CB_STORE_BLOCK || stop-start>RAW_CLUSTER)break;
            end=stop;
            next++;
        }
        if(next>first+1){
            for(size_t index=first;index<next;index++){
                maps[index].raw_start=start-block;
                maps[index].raw_len=end-start;
            }
        }
        first=next;
    }
}
/* Restore::map installs only private RW anonymous ranges on this UFFD.
 * Base mappings and gaps have no entries. Seal before the first prefetch
 * (or start if none), while the guest is still stopped. Only kernel coverage
 * is coalesced: populate and first_mapping still use the original sources. */
static int register_mappings(struct pager *p) {
    if(p->fd<0)return fail("pager registration failed");
    if(p->registered)return 0;
    plan_raw_reads(p);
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
static unsigned clock_victim(struct pager *pager) {
    for(;;){
        unsigned index=pager->hand;
        pager->hand=index+1==pager->cache_blocks?0:index+1;
        if(!pager->slots[index].referenced)return index;
        pager->slots[index].referenced=0;
    }
}
static _Atomic uint64_t *block_profile(struct object *object,uint64_t block,int exact) {
    uint64_t block_index=block/CB_STORE_BLOCK;
    _Atomic uint64_t *profile=object->profile;
    if(profile){
        profile+=exact*CB_PROFILE_STRIDE;
        uint64_t mask=UINT64_C(1)<<(block_index%64);
        _Atomic uint64_t *word=&object->seen[2*(block_index/64)+exact];
        if(!(atomic_load_explicit(word,memory_order_relaxed)&mask) &&
           !(atomic_fetch_or_explicit(word,mask,memory_order_relaxed)&mask))
            atomic_fetch_add_explicit(&profile[CB_PROFILE_UNIQUE],1,memory_order_relaxed);
    }
    return profile;
}
static int read_block(struct object *object,uint64_t block,unsigned char *data,size_t start,
                      size_t bytes,ZSTD_DCtx *decoder,_Atomic uint64_t *profile,int exact,
                      struct prefetch_engine *engine) {
    _Atomic uint64_t *metrics=object->faults;
    size_t payload=bytes;
    if(object->raw_source){
        if(payload_read(object,data+start,bytes,block+start,profile,!exact))return -1;
    }else{
        uint64_t index=block/CB_STORE_BLOCK;
        _Atomic uint64_t *decode=metrics?&metrics[exact?PREFETCH_DECODE:DEMAND_DECODE]:NULL;
        if(unpack_block(object,index,data,bytes,decoder,decode,profile,!exact,engine))return -1;
        payload=aligned(object->index[index].bytes);
    }
    if(metrics)atomic_fetch_add_explicit(&metrics[exact?PREFETCH_READ:DEMAND_READ],payload,memory_order_relaxed);
    return 0;
}
static unsigned char *cached_block(struct pager *pager,const struct mapping *map,uint64_t block,
                                   uint64_t first,uint64_t last,int exact) {
    struct object *object=map->object;
    uint64_t block_index=block/CB_STORE_BLOCK;
    _Atomic uint64_t *profile=block_profile(object,block,exact);
    unsigned index=pager->recent;
    do {
        struct cache_slot *slot=&pager->slots[index];
        if(slot->object==object && slot->block==block_index && first-block>=slot->valid_start &&
           last-block<=slot->valid_start+slot->valid_len){
            slot->referenced=1;
            pager->recent=index;
            pager->hits++;
            if(profile)atomic_fetch_add_explicit(&profile[CB_PROFILE_HITS],1,memory_order_relaxed);
            return pager->decoded+index*CB_STORE_BLOCK;
        }
        index=index+1==pager->cache_blocks?0:index+1;
    } while(index!=pager->recent);

    struct prefetch_engine *engine=pager->engine;
    int shared=0;
    if(!exact && engine){
        pthread_mutex_lock(&engine->lock);
        shared=engine->source==object && engine->block==block && !engine->loading;
        pthread_mutex_unlock(&engine->lock);
    }
    if(shared)pager->hits++;else pager->misses++;
    if(profile)atomic_fetch_add_explicit(&profile[shared?CB_PROFILE_HITS:CB_PROFILE_MISSES],1,memory_order_relaxed);
    index=clock_victim(pager);
    struct cache_slot *slot=&pager->slots[index];
    slot->object=NULL;
    unsigned char *data=pager->decoded+index*CB_STORE_BLOCK;
    size_t start=0,bytes=object->size-block;
    if(bytes>CB_STORE_BLOCK)bytes=CB_STORE_BLOCK;
    if(object->raw_source && !shared){
        if(map->raw_len){
            start=map->raw_start;
            bytes=map->raw_len;
        }else{
            if(map->offset>block)start=map->offset-block;
            uint64_t end=map->offset+map->length-block;
            if(bytes>end)bytes=end;
            bytes-=start;
        }
    }
    if(first-block<start || last-block>start+bytes){
        fail("invalid snapshot cache extent");return NULL;
    }
    if(shared)memcpy(data+start,engine->scratch+start,bytes);
    else if(read_block(object,block,data,start,bytes,pager->decoder,profile,exact,NULL))return NULL;
    *slot=(struct cache_slot){.object=object,.block=block_index,.valid_start=start,.valid_len=bytes,
                              .referenced=exact || !object->raw_source || map->raw_len || shared};
    pager->recent=index;
    return data;
}
static int copy_pages(struct pager *pager,uintptr_t destination,uintptr_t source,
                      uint64_t length,uint64_t *copied) {
    uint64_t cursor=0;
    unsigned retries=0;
    int split=0;
    while(cursor<length){
        struct uffdio_copy copy={.dst=destination+cursor,.src=source+cursor,
                                 .len=split?CB_STORE_ALIGN:length-cursor};
        int result=ioctl(pager->fd,UFFDIO_COPY,&copy);
        if(!result || copy.copy>0){
            uint64_t progress=copy.copy>0?(uint64_t)copy.copy:copy.len;
            if(progress>copy.len || progress%CB_STORE_ALIGN)return fail("invalid partial userfault copy");
            *copied+=progress;
            cursor+=progress;
            retries=0;
            if(result)split=1;
        }else if(errno==EEXIST){
            if(copy.len==CB_STORE_ALIGN)cursor+=CB_STORE_ALIGN;
            split=1;
            retries=0;
        }else if((errno==EINTR || errno==EAGAIN) && retries++<16){
            split=1;
        }else return fail("userfault copy failed: %s",strerror(errno));
    }
    return 0;
}
/* Fill only the effective lineage range. A 64 KiB decode must never overwrite
 * an adjacent range belonging to a newer delta, or an already modified page. */
static int populate(struct pager *p,struct mapping *m,uintptr_t address,uintptr_t end,
                    struct uffdio_range *covered) {
    int exact=covered==NULL;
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
    unsigned char *decoded=cached_block(p,m,block,first,last,exact);
    if(!decoded)return -1;
    uintptr_t destination=m->address+(first-m->offset);
    int skip=covered && covered->start==destination && covered->len==last-first;
    _Atomic uint64_t *profile=m->object->profile;
    uint64_t copied=0,copy_start=profile && !skip?monotonic_ns():0;
    if(!skip){
        uintptr_t source=(uintptr_t)decoded+first-block;
        if(!exact && p->engine){
            uint64_t prefix=offset-first,suffix=prefix+CB_STORE_ALIGN;
            if(copy_pages(p,address,source+prefix,CB_STORE_ALIGN,&copied) ||
               copy_pages(p,destination+suffix,source+suffix,last-first-suffix,&copied) ||
               copy_pages(p,destination,source,prefix,&copied))return -1;
        }else if(copy_pages(p,destination,source,last-first,&copied))return -1;
    }
    if(covered)*covered=(struct uffdio_range){.start=destination,.len=last-first};
    if(metrics) {
        uint64_t finish=monotonic_ns();
        if(copy_start){
            profile+=exact*CB_PROFILE_STRIDE;
            atomic_fetch_add_explicit(&profile[CB_PROFILE_COPY_NS],finish-copy_start,memory_order_relaxed);
            atomic_fetch_add_explicit(&profile[CB_PROFILE_COPY_BYTES],copied,memory_order_relaxed);
        }
        atomic_fetch_add_explicit(&metrics[exact?PREFETCH_COUNT:DEMAND_COUNT],1,memory_order_relaxed);
        atomic_fetch_add_explicit(&metrics[exact?PREFETCH_NS:DEMAND_NS],finish-start,memory_order_relaxed);
    }
    return 0;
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
            if(populate(p,m,first,last,NULL))return -1;
            uint64_t step=CB_STORE_BLOCK-(m->offset+first-m->address)%CB_STORE_BLOCK;
            first+=step;
        }
    }
    return 0;
}
static int compare_jobs(const void *left,const void *right) {
    const struct prefetch_job *lhs=*(struct prefetch_job *const *)left;
    const struct prefetch_job *rhs=*(struct prefetch_job *const *)right;
    if(lhs->map!=rhs->map)return lhs->map<rhs->map?-1:1;
    return (lhs->block>rhs->block)-(lhs->block<rhs->block);
}
int cb_pager_enqueue_v1(void *handle,void *address,uint64_t length) {
    struct pager *pager=handle;
    uintptr_t start=(uintptr_t)address;
    if(!pager || pager->running || !length || start%CB_STORE_ALIGN || length%CB_STORE_ALIGN ||
       length>UINTPTR_MAX-start)return fail("invalid async prefetch range");
    if(register_mappings(pager))return -1;
    struct prefetch_engine *engine=pager->engine;
    if(!engine){
        engine=calloc(1,sizeof(*engine));
        if(!engine)return fail("prefetch allocation failed");
        if(pthread_mutex_init(&engine->lock,NULL)){
            free(engine);return fail("prefetch mutex failed");
        }
        if(pthread_cond_init(&engine->changed,NULL)){
            pthread_mutex_destroy(&engine->lock);free(engine);return fail("prefetch cond failed");
        }
        pager->engine=engine;
    }
    if(engine->stats.state!=CB_PREFETCH_RUNNING)return fail("prefetch already cancelled");
    uintptr_t stop=start+length;
    for(size_t index=first_mapping(pager,start);index<pager->count && pager->maps[index].address<stop;index++){
        struct mapping *map=&pager->maps[index];
        uint64_t first=map->offset+(start>map->address?start-map->address:0);
        uint64_t last=map->offset+(stop-map->address<map->length?stop-map->address:map->length);
        while(first<last){
            if(engine->count==engine->capacity){
                size_t capacity=engine->capacity?2*engine->capacity:32;
                if(capacity>SIZE_MAX/sizeof(*engine->jobs))return fail("prefetch queue overflow");
                void *jobs=realloc(engine->jobs,capacity*sizeof(*engine->jobs));
                if(!jobs)return fail("prefetch queue allocation failed");
                engine->jobs=jobs;engine->capacity=capacity;
            }
            uint64_t block=first/CB_STORE_BLOCK*CB_STORE_BLOCK;
            unsigned shift=(first-block)/CB_STORE_ALIGN;
            unsigned pages=((last-block<CB_STORE_BLOCK?last-block:CB_STORE_BLOCK)/CB_STORE_ALIGN)-shift;
            engine->jobs[engine->count++]=(struct prefetch_job){
                .map=map,.block=block,.pages=((1U<<pages)-1)<<shift};
            first+=pages*CB_STORE_ALIGN;
        }
    }
    return 0;
}
static void notify_pager(struct pager *pager) {
    uint64_t one=1;
    ssize_t written;
    do {written=write(pager->stop,&one,sizeof(one));} while(written<0 && errno==EINTR);
    if(written!=sizeof(one) && errno!=EAGAIN)abort();
}
static int prefetch_ready(struct prefetch_engine *engine,struct prefetch_job *job) {
    struct pressure_board *board=job->map->object->pressure;
    for(;;){
        pthread_mutex_lock(&engine->lock);
        if(engine->stats.state!=CB_PREFETCH_RUNNING || atomic_load(&job->served)){
            pthread_mutex_unlock(&engine->lock);return 0;
        }
        if(engine->busy || engine->promoted){
            engine->stats.yields++;
            pthread_cond_wait(&engine->changed,&engine->lock);
            pthread_mutex_unlock(&engine->lock);
            continue;
        }
        uint64_t until=engine->quiet_until;
        pthread_mutex_unlock(&engine->lock);
        uint64_t now=monotonic_ns();
        if(now>=until){
            if(!demand_pressure(board))return 1;
            if(board)atomic_fetch_add(&board->yields,1);
            until=now+100000;
        }
        struct timespec deadline={.tv_sec=until/1000000000,.tv_nsec=until%1000000000};
        pthread_mutex_lock(&engine->lock);
        if(engine->stats.state==CB_PREFETCH_RUNNING){
            engine->stats.yields++;
            pthread_cond_clockwait(&engine->changed,&engine->lock,CLOCK_MONOTONIC,&deadline);
        }
        pthread_mutex_unlock(&engine->lock);
    }
}
static int prefetch_load(struct pager *pager,struct prefetch_job *job) {
    struct prefetch_engine *engine=pager->engine;
    struct object *object=job->map->object;
    for(;;){
        if(!prefetch_ready(engine,job))return 1;
        pthread_mutex_lock(&engine->lock);
        if(!engine->busy && !engine->promoted && monotonic_ns()>=engine->quiet_until)break;
        pthread_mutex_unlock(&engine->lock);
    }
    if(engine->stats.state!=CB_PREFETCH_RUNNING || atomic_load(&job->served)){
        pthread_mutex_unlock(&engine->lock);return 1;
    }
    int hit=engine->source==object && engine->block==job->block;
    engine->loading=!hit;
    engine->source=object;
    engine->block=job->block;
    pthread_mutex_unlock(&engine->lock);
    _Atomic uint64_t *profile=block_profile(object,job->block,1);
    if(profile)atomic_fetch_add(&profile[hit?CB_PROFILE_HITS:CB_PROFILE_MISSES],1);
    if(hit)return 0;
    size_t bytes=object->size-job->block;
    if(bytes>CB_STORE_BLOCK)bytes=CB_STORE_BLOCK;
    int result=read_block(object,job->block,engine->scratch,0,bytes,engine->decoder,profile,1,engine);
    pthread_mutex_lock(&engine->lock);
    if(result)engine->source=NULL;
    engine->loading=0;
    int notify=engine->promoted;
    pthread_mutex_unlock(&engine->lock);
    if(notify)notify_pager(pager);
    return result;
}
static int prefetch_copy(struct pager *pager,struct prefetch_job *job,uint64_t *copied) {
    struct mapping *map=job->map;
    struct prefetch_engine *engine=pager->engine;
    for(unsigned page=0;job->pages>>page;page++){
        if(!(job->pages&(1U<<page)))continue;
        uint64_t offset=page*CB_STORE_ALIGN;
        for(unsigned retry=0;;retry++){
            if(!prefetch_ready(engine,job))return 1;
            struct uffdio_copy copy={.dst=map->address+(job->block+offset-map->offset),
                .src=(uintptr_t)engine->scratch+offset,.len=CB_STORE_ALIGN};
            if(!ioctl(pager->fd,UFFDIO_COPY,&copy) || copy.copy==CB_STORE_ALIGN){
                *copied+=CB_STORE_ALIGN;break;
            }
            if(copy.copy>0)return -1;
            if(errno==EEXIST)break;
            if((errno!=EAGAIN && errno!=EINTR) || retry>=16)return -1;
        }
    }
    return 0;
}
static void *prefetch_main(void *handle) {
    struct pager *pager=handle;
    struct prefetch_engine *engine=pager->engine;
    setpriority(PRIO_PROCESS,0,10);
    pthread_mutex_lock(&engine->lock);
    while(!engine->armed && engine->stats.state==CB_PREFETCH_RUNNING)
        pthread_cond_wait(&engine->changed,&engine->lock);
    pthread_mutex_unlock(&engine->lock);
    for(size_t index=0;index<engine->count;index++){
        struct prefetch_job *job=&engine->jobs[index];
        struct object *object=job->map->object;
        uint64_t start=monotonic_ns(),copied=0;
        int result=prefetch_load(pager,job);
        uint64_t copy_start=monotonic_ns();
        if(!result)result=prefetch_copy(pager,job,&copied);
        uint64_t finish=monotonic_ns();
        if(object->faults && (result<=0 || copied)){
            atomic_fetch_add(&object->faults[PREFETCH_COUNT],1);
            atomic_fetch_add(&object->faults[PREFETCH_NS],finish-start);
            if(object->profile){
                atomic_fetch_add(&object->profile[CB_PROFILE_STRIDE+CB_PROFILE_COPY_BYTES],copied);
                atomic_fetch_add(&object->profile[CB_PROFILE_STRIDE+CB_PROFILE_COPY_NS],finish-copy_start);
            }
        }
        pthread_mutex_lock(&engine->lock);
        engine->stats.copied_bytes+=copied;
        engine->stats.errors+=result<0;
        engine->stats.completed++;
        int stop=engine->stats.state!=CB_PREFETCH_RUNNING;
        pthread_mutex_unlock(&engine->lock);
        if(stop)break;
    }
    return NULL;
}
static int prefetch_start(struct pager *pager) {
    struct prefetch_engine *engine=pager->engine;
    if(!engine || !engine->count || engine->stats.state!=CB_PREFETCH_RUNNING)return 0;
    engine->index=malloc(engine->count*sizeof(*engine->index));
    engine->scratch=buffer(CB_STORE_BLOCK);
    engine->decoder=ZSTD_createDCtx();
    if(!engine->index || !engine->scratch || !engine->decoder)return fail("prefetch allocation failed");
    for(size_t index=0;index<engine->count;index++)engine->index[index]=&engine->jobs[index];
    qsort(engine->index,engine->count,sizeof(*engine->index),compare_jobs);
    int code=pthread_create(&engine->worker,NULL,prefetch_main,pager);
    if(code)return fail("prefetch thread: %s",strerror(code));
    engine->started=1;
    return 0;
}
int cb_pager_arm_v1(void *handle) {
    struct pager *pager=handle;
    if(!pager || !pager->running)return fail("arm requires running pager");
    struct prefetch_engine *engine=pager->engine;
    if(!engine)return 0;
    pthread_mutex_lock(&engine->lock);
    int cancelled=engine->stats.state!=CB_PREFETCH_RUNNING;
    if(!cancelled && !engine->armed){
        engine->armed=1;
        engine->quiet_until=monotonic_ns()+PREFETCH_QUIET_NS;
    }
    pthread_cond_broadcast(&engine->changed);
    pthread_mutex_unlock(&engine->lock);
    return cancelled?fail("prefetch cancelled"):0;
}
int cb_pager_cancel_v1(void *handle) {
    struct pager *pager=handle;
    if(!pager || !pager->engine)return 0;
    struct prefetch_engine *engine=pager->engine;
    pthread_mutex_lock(&engine->lock);
    if(engine->stats.state==CB_PREFETCH_RUNNING)engine->stats.state=CB_PREFETCH_QUIESCING;
    pthread_cond_broadcast(&engine->changed);
    pthread_mutex_unlock(&engine->lock);
    return 0;
}
int cb_pager_drain_v1(void *handle) {
    struct pager *pager=handle;
    if(!pager || !pager->engine)return 0;
    struct prefetch_engine *engine=pager->engine;
    cb_pager_cancel_v1(pager);
    pthread_mutex_lock(&engine->lock);
    while(engine->stats.state==CB_PREFETCH_DRAINING)pthread_cond_wait(&engine->changed,&engine->lock);
    if(engine->stats.state!=CB_PREFETCH_CLOSED){
        engine->stats.state=CB_PREFETCH_DRAINING;
        pthread_mutex_unlock(&engine->lock);
        if(engine->started)pthread_join(engine->worker,NULL);
        pthread_mutex_lock(&engine->lock);
        engine->stats.state=CB_PREFETCH_CLOSED;
        pthread_cond_broadcast(&engine->changed);
    }
    pthread_mutex_unlock(&engine->lock);
    return 0;
}
int cb_pager_stats_v1(void *handle,struct cb_prefetch_stats_v1 *stats) {
    struct pager *pager=handle;
    if(!pager || !stats)return fail("invalid prefetch stats");
    struct prefetch_engine *engine=pager->engine;
    if(!engine){*stats=(struct cb_prefetch_stats_v1){.state=CB_PREFETCH_CLOSED};return 0;}
    pthread_mutex_lock(&engine->lock);
    *stats=engine->stats;
    pthread_mutex_unlock(&engine->lock);
    return 0;
}
static void record_fault(struct object *object,uint64_t offset) {
    if(!object->faults || atomic_load_explicit(&object->recorded,memory_order_relaxed)>=DEMAND_COUNT-1)return;
    size_t sample=atomic_fetch_add_explicit(&object->recorded,1,memory_order_relaxed)+1;
    if(sample<DEMAND_COUNT)atomic_store_explicit(&object->faults[sample],offset+1,memory_order_relaxed);
}
static int promote_fault(struct prefetch_engine *engine,struct mapping *map,uintptr_t address) {
    uint64_t offset=map->offset+(address-map->address);
    struct prefetch_job key={.map=map,.block=offset/CB_STORE_BLOCK*CB_STORE_BLOCK};
    struct prefetch_job *target=&key;
    struct prefetch_job **match=bsearch(&target,engine->index,engine->count,sizeof(target),compare_jobs);
    int queued=0;
    if(match){
        while(match>engine->index && !compare_jobs(&target,match-1))match--;
        while(match<engine->index+engine->count && !compare_jobs(&target,match)){
            queued|=!atomic_exchange(&(*match)->served,1);
            match++;
        }
    }
    pthread_mutex_lock(&engine->lock);
    int defer=engine->loading && engine->source==map->object && engine->block==key.block;
    if(defer)engine->promoted=1;
    if(defer || queued)engine->stats.promotions++;
    pthread_mutex_unlock(&engine->lock);
    if(!defer)return 0;
    if(engine->pending_count==engine->pending_capacity){
        size_t capacity=engine->pending_capacity?engine->pending_capacity*2:FAULT_BATCH;
        void *pending=realloc(engine->pending,capacity*sizeof(*engine->pending));
        if(!pending)return fail("pending fault allocation failed");
        engine->pending=pending;engine->pending_capacity=capacity;
    }
    engine->pending[engine->pending_count++]=address;
    return 1;
}
static int service_fault(struct pager *pager,uintptr_t address,struct uffdio_range *covered,int replay) {
    size_t position=first_mapping(pager,address);
    if(position>=pager->count || address<pager->maps[position].address)
        return fail("userfault address outside snapshot mappings");
    struct mapping *map=&pager->maps[position];
    if(!replay && pager->engine && pager->engine->index){
        int promoted=promote_fault(pager->engine,map,address);
        if(promoted)return promoted<0?-1:0;
    }
    if(populate(pager,map,address,0,covered))return -1;
    record_fault(map->object,map->offset+(address-map->address));
    struct uffdio_range range={.start=address,.len=CB_STORE_ALIGN};
    if(ioctl(pager->fd,UFFDIO_WAKE,&range))return fail("userfault wake failed: %s",strerror(errno));
    return 0;
}
static int drain_faults(struct pager *pager) {
    struct uffd_msg messages[FAULT_BATCH];
    ssize_t got=read(pager->fd,messages,sizeof(messages));
    if(got<0 && (errno==EAGAIN || errno==EINTR))return 0;
    if(got<=0 || got%sizeof(*messages))return fail("invalid userfault batch");
    struct uffdio_range covered={0};
    for(size_t index=0;index<(size_t)got/sizeof(*messages);index++){
        if(atomic_load_explicit(&pager->stopping,memory_order_relaxed))break;
        if(messages[index].event!=UFFD_EVENT_PAGEFAULT)return fail("invalid userfault event");
        uintptr_t address=messages[index].arg.pagefault.address & ~(uintptr_t)4095;
        if(service_fault(pager,address,&covered,0))return -1;
    }
    return 0;
}
static void *pager_main(void *handle) {
    struct pager *p=handle;struct pollfd fds[2]={{.fd=p->fd,.events=POLLIN},{.fd=p->stop,.events=POLLIN}};
    struct prefetch_engine *engine=p->engine;
    for(;;){
        int polled=poll(fds,2,-1);if(polled<0&&errno==EINTR)continue;
        if(polled<0)goto fatal;
        if(atomic_load(&p->stopping))return NULL;
        if(engine){
            pthread_mutex_lock(&engine->lock);
            engine->busy=1;
            pthread_mutex_unlock(&engine->lock);
        }
        if(fds[1].revents){
            uint64_t value;
            ssize_t bytes;
            do {bytes=read(p->stop,&value,sizeof(value));} while(bytes<0 && errno==EINTR);
            if(atomic_load(&p->stopping))return NULL;
            if(bytes!=sizeof(value) || !engine){fail("invalid pager notification");goto fatal;}
            struct uffdio_range covered={0};
            for(size_t index=0;index<engine->pending_count;index++)
                if(service_fault(p,engine->pending[index],&covered,1))goto fatal;
            engine->pending_count=0;
            pthread_mutex_lock(&engine->lock);
            engine->promoted=0;
            pthread_mutex_unlock(&engine->lock);
        }
        if(fds[0].revents && drain_faults(p))goto fatal;
        if(engine){
            pthread_mutex_lock(&engine->lock);
            engine->busy=0;
            engine->quiet_until=monotonic_ns()+PREFETCH_QUIET_NS;
            pthread_cond_signal(&engine->changed);
            pthread_mutex_unlock(&engine->lock);
        }
    }
fatal:
    /* Never turn missing/corrupt data into zero pages or leave KVM hanging. */
    dprintf(STDERR_FILENO,"CLAWBOX_SNAPSHOT_FATAL: %s\n",cb_store_error());_exit(70);
}
int cb_pager_start(void *handle) {
    struct pager *p=handle;if(p->running)return fail("pager already running");
    if(register_mappings(p))return -1;
    if(prefetch_start(p)){cb_pager_drain_v1(p);return -1;}
    int code=pthread_create(&p->thread,NULL,pager_main,p);
    if(code){cb_pager_drain_v1(p);return fail("pager thread: %s",strerror(code));}
    p->running=1;return 0;
}
void cb_pager_close(void *handle) {
    struct pager *p=handle;if(!p)return;
    cb_pager_drain_v1(p);
    if(p->running){
        atomic_store(&p->stopping,1);
        notify_pager(p);
        pthread_join(p->thread,NULL);
    }
    struct prefetch_engine *engine=p->engine;
    if(engine){
        pthread_cond_destroy(&engine->changed);
        pthread_mutex_destroy(&engine->lock);
        ZSTD_freeDCtx(engine->decoder);
        free(engine->scratch);free(engine->jobs);free(engine->index);free(engine->pending);free(engine);
    }
    if(p->fd>=0)close(p->fd);
    if(p->stop>=0)close(p->stop);
    ZSTD_freeDCtx(p->decoder);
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
