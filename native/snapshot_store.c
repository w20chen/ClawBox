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
#include <unistd.h>

size_t ZSTD_compressBound(size_t);
size_t ZSTD_compress(void *, size_t, const void *, size_t, int);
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
    int source, cache, ready, node, lease, direct_mapping;
    uint64_t size, blocks, data_offset;
    struct entry *index;
    char *container_path, *cache_path;
    pthread_mutex_t lock;
};
struct mapping { struct object *object; uintptr_t address; uint64_t offset, length; };
struct pager {
    int fd, stop, running;
    pthread_t thread;
    struct mapping *maps;
    size_t count, capacity;
};
static _Thread_local char error_text[512];
static char *service_socket;
int cb_store_set_service(const char *path) {
    if(service_socket){free(service_socket);service_socket=NULL;}
    if(path){service_socket=strdup(path);if(!service_socket)return -1;}
    return 0;
}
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
static int direct_fd(const char *path,int flags) {
    int fd=open(path,flags|O_CLOEXEC|O_NOFOLLOW,0600);
    if(fd<0) return fail("open %s: %s",path,strerror(errno));
    struct statfs fs;
    if(fstatfs(fd,&fs)) {close(fd);return fail("statfs: %s",strerror(errno));}
    if(fs.f_type!=TMPFS_MAGIC && fcntl(fd,F_SETFL,fcntl(fd,F_GETFL)|O_DIRECT)) {
        close(fd);return fail("O_DIRECT required for snapshot SSD storage: %s",strerror(errno));
    }
    return fd;
}
static int pack_file(const char *source,const char *destination,int compress,int repack) {
    int in=-1,out=-1,rc=-1; void *raw=NULL,*encoded=NULL,*metadata=NULL;
    struct entry *old_index=NULL; void *old_payload=NULL;
    struct stat stat; struct header h={0};
    in=direct_fd(source,O_RDONLY); if(in<0) goto done;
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
    metadata=buffer(h.data_offset);raw=buffer(CB_STORE_BLOCK);encoded=buffer(aligned(ZSTD_compressBound(CB_STORE_BLOCK)));
    if(!metadata||!raw||!encoded) {fail("snapshot pack allocation failed");goto done;}
    memset(metadata,0,h.data_offset);memcpy(metadata,&h,sizeof(h));
    struct entry *index=(struct entry *)((char *)metadata+CB_STORE_ALIGN);
    out=direct_fd(destination,O_RDWR|O_CREAT|O_EXCL);if(out<0) goto done;
    uint64_t cursor=h.data_offset;
    memset(raw,0,CB_STORE_BLOCK);
    uint64_t zero_hash=checksum(raw,CB_STORE_BLOCK);
    size_t tail=h.logical_size%CB_STORE_BLOCK;
    uint64_t tail_zero_hash=tail?checksum(raw,tail):zero_hash;
    for(uint64_t i=0;i<h.blocks;i++) {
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
        } else {
            off_t data=lseek(in,start,SEEK_DATA);
            if(data<0 && errno!=ENXIO) {fail("snapshot source requires SEEK_DATA: %s",strerror(errno));goto done;}
            if(data<0 || (uint64_t)data>=start+length) {
                uint64_t stop=data<0?h.blocks:(uint64_t)data/CB_STORE_BLOCK;
                if(stop>h.blocks)stop=h.blocks;
                for(;i<stop;i++)index[i].checksum=(i+1==h.blocks)?tail_zero_hash:zero_hash;
                i--;continue;
            }
            else if(read_full(in,raw,length,start)) goto done;
        }
        if(zero_block(raw,length)) {
            index[i].checksum=length==CB_STORE_BLOCK?zero_hash:tail_zero_hash;
            continue;
        }
        index[i].checksum=checksum(raw,length);
        size_t size=length;void *payload=raw;index[i].encoding=BLOCK_RAW;
        if(compress) {
            size=ZSTD_compress(encoded,aligned(ZSTD_compressBound(CB_STORE_BLOCK)),raw,length,1);
            if(ZSTD_isError(size)) {fail("Zstd compression failed");goto done;}
            if(aligned(size)<length) {payload=encoded;index[i].encoding=BLOCK_ZSTD;memset((char *)encoded+size,0,aligned(size)-size);}
            else size=length;
        }
        index[i].offset=compress?cursor:h.data_offset+start;index[i].bytes=size;
        if(write_full(out,payload,aligned(size),index[i].offset)) goto done;
        cursor+=aligned(size);
    }
    if(!compress && ftruncate(out,h.data_offset+h.logical_size)){fail("raw snapshot size failed");goto done;}
    if(write_full(out,metadata,h.data_offset,0)||fsync(out)) {fail("snapshot commit failed: %s",strerror(errno));goto done;}
    rc=0;
done:
    if(in>=0)close(in);
    if(out>=0){close(out);if(rc)unlink(destination);}
    free(raw);free(encoded);free(metadata);free(old_index);free(old_payload);return rc;
}
int cb_store_pack(const char *source,const char *destination,int compress) {
    return pack_file(source,destination,compress,0);
}
int cb_store_repack(const char *source,const char *destination,int compress) {
    return pack_file(source,destination,compress,1);
}

int cb_store_copy(const char *source,const char *destination) {
    int in=-1,out=-1,rc=-1;void *bytes=buffer(1024*1024);struct stat st;
    if(!bytes)return fail("copy allocation failed");
    in=direct_fd(source,O_RDONLY);if(in<0)goto done;
    if(fstat(in,&st)||st.st_size<=0||st.st_size%CB_STORE_ALIGN){fail("invalid packed file size");goto done;}
    out=direct_fd(destination,O_WRONLY|O_CREAT|O_EXCL);if(out<0)goto done;
    for(uint64_t offset=0;offset<(uint64_t)st.st_size;) {
        size_t n=(uint64_t)st.st_size-offset;if(n>1024*1024)n=1024*1024;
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

void *cb_store_open(const char *container,const char *cache,int node) {
    struct object *o=calloc(1,sizeof(*o));void *head=buffer(CB_STORE_ALIGN);
    if(!o||!head) {free(o);free(head);fail("snapshot open allocation failed");return NULL;}
    o->source=o->cache=o->ready=o->lease=-1;o->node=node;pthread_mutex_init(&o->lock,NULL);
    o->container_path=strdup(container);o->cache_path=strdup(cache);
    if(!o->container_path||!o->cache_path){fail("object path allocation failed");goto error;}
    char *lease=NULL;
    if(asprintf(&lease,"%s.lease",cache)<0){fail("lease path allocation failed");goto error;}
    o->lease=open(lease,O_RDWR|O_CREAT|O_CLOEXEC|O_NOFOLLOW,0600);free(lease);
    if(o->lease<0||flock(o->lease,LOCK_SH)){fail("snapshot object lease failed");goto error;}
    o->source=direct_fd(container,O_RDONLY);if(o->source<0) goto error;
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
    struct statfs source_fs;
    if(fstatfs(o->source,&source_fs)){fail("snapshot statfs failed");goto error;}
    if(source_fs.f_type==TMPFS_MAGIC && h.reserved[0]==1) {
        if((uint64_t)st.st_size!=h.data_offset+h.logical_size){fail("invalid raw snapshot length");goto error;}
        for(uint64_t i=0;i<o->blocks;i++)if(o->index[i].encoding!=BLOCK_ZERO
            &&(o->index[i].encoding!=BLOCK_RAW||o->index[i].offset!=h.data_offset+i*CB_STORE_BLOCK)) {
            fail("raw snapshot block is not directly mappable");goto error;
        }
        o->direct_mapping=1;
        o->cache=open(container,O_RDWR|O_CLOEXEC|O_NOFOLLOW);
    } else {
        o->cache=open(cache,O_RDWR|O_CREAT|O_CLOEXEC|O_NOFOLLOW,0600);
    }
    if(o->cache<0) {fail("open decoded cache: %s",strerror(errno));goto error;}
    struct statfs fs;
    if(fstatfs(o->cache,&fs)||fs.f_type!=TMPFS_MAGIC) {fail("decoded snapshot cache must be tmpfs");goto error;}
    char *ready=NULL;if(asprintf(&ready,"%s.ready",cache)<0){fail("ready path allocation failed");goto error;}
    o->ready=open(ready,O_RDWR|O_CREAT|O_CLOEXEC|O_NOFOLLOW,0600);free(ready);
    if(o->ready<0 || flock(o->ready,LOCK_EX)) {fail("lock decoded cache: %s",strerror(errno));goto error;}
    if(fstat(o->cache,&st)|| (!o->direct_mapping && st.st_size && (uint64_t)st.st_size!=o->size)) {fail("decoded cache size mismatch");goto error;}
    uint64_t binding[2]={o->size,14695981039346656037ULL};
    for(uint64_t i=0;i<o->blocks;i++){binding[1]^=o->index[i].checksum;binding[1]*=1099511628211ULL;}
    struct stat ready_stat;
    if(fstat(o->ready,&ready_stat)){fail("ready stat failed");goto error;}
    if(ready_stat.st_size) {
        uint64_t saved[2];
        if((uint64_t)ready_stat.st_size!=CB_STORE_ALIGN+o->blocks||read_full(o->ready,saved,sizeof(saved),0)
            ||memcmp(saved,binding,sizeof(saved))){fail("decoded cache belongs to another snapshot version");goto error;}
    } else {
        if(st.st_blocks&&!o->direct_mapping){fail("decoded cache has data without a committed identity");goto error;}
        if(ftruncate(o->ready,CB_STORE_ALIGN+o->blocks)||write_full(o->ready,binding,sizeof(binding),0))goto error;
        {
            unsigned char *bits=calloc(o->blocks,1);
            if(!bits){fail("raw ready allocation failed");goto error;}
            if(o->direct_mapping)for(uint64_t i=0;i<o->blocks;i++)bits[i]=o->index[i].encoding!=BLOCK_ZERO;
            int bad=write_full(o->ready,bits,o->blocks,CB_STORE_ALIGN);free(bits);if(bad)goto error;
        }
    }
    if(!o->direct_mapping && ftruncate(o->cache,o->size)) {fail("size decoded cache: %s",strerror(errno));goto error;}
    if(flock(o->cache,LOCK_SH)){fail("decoded cache lease failed");goto error;}
    flock(o->ready,LOCK_UN);free(head);return o;
error:
    free(head);cb_store_close(o);return NULL;
}

static int place(struct object *o,uint64_t offset,size_t length) {
    if(o->node<0)return 0;
    void *p=mmap(NULL,length,PROT_READ,MAP_SHARED,o->cache,offset+(o->direct_mapping?o->data_offset:0));
    if(p==MAP_FAILED)return fail("map decoded block: %s",strerror(errno));
    size_t count=length/4096;void *pages[CB_STORE_BLOCK/4096];int nodes[CB_STORE_BLOCK/4096],status[CB_STORE_BLOCK/4096];
    for(size_t i=0;i<count;i++){pages[i]=(char *)p+i*4096;nodes[i]=o->node;(void)*(volatile unsigned char *)pages[i];}
    int rc=0;long moved=0;
    for(int attempt=0;attempt<=3;attempt++) {
        /* The service allocates under the target NUMA policy. A migration
         * request, even for correctly placed pages, enters lru_cache_disable
         * and expedited RCU on Linux. Query first; only repair misplacement. */
        long queried=numa_move_pages(0,count,pages,NULL,status,0);
        int good=queried==0;for(size_t i=0;good&&i<count;i++)if(status[i]!=o->node)good=0;
        if(good)break;
        if(attempt==3||queried<0){rc=fail("decoded block NUMA placement failed: node=%d move=%ld query=%ld",o->node,moved,queried);break;}
        moved=numa_move_pages(0,count,pages,nodes,status,4);
        if(moved<0){rc=fail("decoded block NUMA migration failed: node=%d move=%ld",o->node,moved);break;}
        if(moved)usleep(1000);
    }
    munmap(p,length);return rc;
}
struct fill_request { uint64_t offset,length; int32_t node; char container[2048],cache[2048]; uint32_t padding; };
struct fill_response { int32_t status; char error[508]; };
static int service_fill(struct object *o,uint64_t offset,uint64_t length) {
    struct sockaddr_un address={.sun_family=AF_UNIX};
    struct fill_request request={.offset=offset,.length=length,.node=o->node};
    if(strlen(service_socket)>=sizeof(address.sun_path)||strlen(o->container_path)>=sizeof(request.container)
        ||strlen(o->cache_path)>=sizeof(request.cache))return fail("snapshot service path too long");
    strcpy(address.sun_path,service_socket);strcpy(request.container,o->container_path);strcpy(request.cache,o->cache_path);
    int fd=socket(AF_UNIX,SOCK_STREAM|SOCK_CLOEXEC,0);
    if(fd<0)return fail("snapshot service socket: %s",strerror(errno));
    struct timeval timeout={.tv_sec=60};
    setsockopt(fd,SOL_SOCKET,SO_RCVTIMEO,&timeout,sizeof(timeout));
    setsockopt(fd,SOL_SOCKET,SO_SNDTIMEO,&timeout,sizeof(timeout));
    int rc=-1;struct fill_response response={0};
    if(connect(fd,(struct sockaddr *)&address,sizeof(address))) {fail("snapshot service unavailable: %s",strerror(errno));goto done;}
    size_t sent=0;
    while(sent<sizeof(request)) {
        ssize_t n=send(fd,(char *)&request+sent,sizeof(request)-sent,MSG_NOSIGNAL);
        if(n<0&&errno==EINTR)continue;
        if(n<=0){fail("snapshot service send failed");goto done;}sent+=n;
    }
    size_t received=0;
    while(received<sizeof(response)) {
        ssize_t n=recv(fd,(char *)&response+received,sizeof(response)-received,0);
        if(n<0&&errno==EINTR)continue;
        if(n<=0){fail("snapshot service reply failed");goto done;}received+=n;
    }
    if(response.status){response.error[sizeof(response.error)-1]=0;fail("snapshot service: %s",response.error);goto done;}
    rc=0;
done:close(fd);return rc;
}
int cb_store_fill(void *handle,uint64_t offset,uint64_t length) {
    struct object *o=handle;if(!o||offset>o->size||length>o->size-offset)return fail("decoded range outside snapshot");
    if(!length)return 0;
    if(service_socket)return service_fill(o,offset,length);
    void *raw=buffer(CB_STORE_BLOCK),*encoded=buffer(CB_STORE_BLOCK);int rc=-1;
    if(!raw||!encoded){fail("decoded buffer allocation failed");goto done;}
    pthread_mutex_lock(&o->lock);
    if(flock(o->ready,LOCK_EX)){fail("decoded cache lock failed");goto unlocked;}
    for(uint64_t i=offset/CB_STORE_BLOCK;i<(offset+length+CB_STORE_BLOCK-1)/CB_STORE_BLOCK;i++) {
        unsigned char ready=0;
        if(read_full(o->ready,&ready,1,CB_STORE_ALIGN+i))goto locked;
        if(ready==1)continue;
        if(ready){fail("invalid decoded block state");goto locked;}
        struct entry *entry=&o->index[i];uint64_t start=i*CB_STORE_BLOCK;
        size_t bytes=o->size-start<CB_STORE_BLOCK?o->size-start:CB_STORE_BLOCK;
        if(entry->encoding==BLOCK_ZERO)memset(raw,0,bytes);
        else {
            if(read_full(o->source,encoded,aligned(entry->bytes),entry->offset))goto locked;
            if(entry->encoding==BLOCK_RAW)memcpy(raw,encoded,bytes);
            else {
                size_t decoded=ZSTD_decompress(raw,CB_STORE_BLOCK,encoded,entry->bytes);
                if(ZSTD_isError(decoded)||decoded!=bytes){fail("corrupt compressed snapshot block");goto locked;}
            }
        }
        if(checksum(raw,bytes)!=entry->checksum){fail("snapshot block checksum mismatch");goto locked;}
        /* Write whole immutable pages before waking faults. A second mapping
         * can see a completed page while other pages of this block are filled. */
        if(write_full(o->cache,raw,bytes,start+(o->direct_mapping?o->data_offset:0))||place(o,start,bytes))goto locked;
        ready=1;if(write_full(o->ready,&ready,1,CB_STORE_ALIGN+i))goto locked;
    }
    rc=0;
locked:flock(o->ready,LOCK_UN);
unlocked:pthread_mutex_unlock(&o->lock);
done:free(raw);free(encoded);return rc;
}
int cb_store_fd(void *handle){return ((struct object *)handle)->cache;}
int cb_store_discard(void *handle,uint64_t offset,uint64_t length) {
    struct object *o=handle;
    if(!o||o->direct_mapping||offset%CB_STORE_BLOCK||!length
       ||offset>o->size||length>o->size-offset
       ||(length%CB_STORE_BLOCK&&offset+length!=o->size))
        return fail("discard requires complete decoded blocks and an immutable disk backing");
    int rc=-1;
    pthread_mutex_lock(&o->lock);
    if(flock(o->ready,LOCK_EX)){fail("discard bitmap lock: %s",strerror(errno));goto unlocked;}
    /* tmpfs hole punching invalidates clean file mappings, retaining anonymous
     * MAP_PRIVATE CoW pages. Subsequent missing faults refill from the immutable
     * source. Never truncate/recreate the inode mapped by live VMs. */
    if(fallocate(o->cache,FALLOC_FL_PUNCH_HOLE|FALLOC_FL_KEEP_SIZE,offset,length)) {
        fail("discard decoded blocks: %s",strerror(errno));goto locked;
    }
    unsigned char zeros[4096]={0};
    uint64_t count=(length+CB_STORE_BLOCK-1)/CB_STORE_BLOCK;
    for(uint64_t i=0;i<count;) {
        size_t n=count-i;if(n>sizeof(zeros))n=sizeof(zeros);
        if(write_full(o->ready,zeros,n,CB_STORE_ALIGN+offset/CB_STORE_BLOCK+i))goto locked;
        i+=n;
    }
    rc=0;
locked:flock(o->ready,LOCK_UN);
unlocked:pthread_mutex_unlock(&o->lock);return rc;
}
uint64_t cb_store_size(void *handle){return ((struct object *)handle)->size;}
int cb_store_direct_mapping(void *handle){return ((struct object *)handle)->direct_mapping;}
int cb_store_mapping_fd(void *handle){struct object *o=handle;return o->direct_mapping?o->source:o->cache;}
uint64_t cb_store_mapping_offset(void *handle){struct object *o=handle;return o->direct_mapping?o->data_offset:0;}
void cb_store_close(void *handle) {
    struct object *o=handle;if(!o)return;
    if(o->source>=0)close(o->source);
    if(o->cache>=0)close(o->cache);
    if(o->ready>=0)close(o->ready);
    if(o->lease>=0)close(o->lease);
    free(o->index);free(o->container_path);free(o->cache_path);pthread_mutex_destroy(&o->lock);free(o);
}
void *cb_pager_create(void) {
    struct pager *p=calloc(1,sizeof(*p));if(!p){fail("pager allocation failed");return NULL;}
    p->stop=-1;p->fd=syscall(SYS_userfaultfd,O_CLOEXEC|O_NONBLOCK);
    if(p->fd<0){fail("userfaultfd requires host permission: %s",strerror(errno));goto error;}
    struct uffdio_api api={.api=UFFD_API,.features=UFFD_FEATURE_MISSING_SHMEM};
    if(ioctl(p->fd,UFFDIO_API,&api)){fail("UFFD missing shmem is required: %s",strerror(errno));goto error;}
    p->stop=eventfd(0,EFD_CLOEXEC|EFD_NONBLOCK);if(p->stop<0){fail("pager eventfd failed");goto error;}
    return p;
error:cb_pager_close(p);return NULL;
}
int cb_pager_map(void *pager,void *object,void *address,uint64_t offset,uint64_t length) {
    struct pager *p=pager;struct object *o=object;
    if(p->running||!length||(uintptr_t)address%4096||offset%4096||length%4096
        ||offset>o->size||length>o->size-offset)return fail("invalid pager mapping");
    if(p->count==p->capacity){size_t n=p->capacity?p->capacity*2:32;void *maps=realloc(p->maps,n*sizeof(*p->maps));
        if(!maps)return fail("pager map allocation failed");
        p->maps=maps;p->capacity=n;}
    struct uffdio_register r={.range={.start=(uintptr_t)address,.len=length},.mode=UFFDIO_REGISTER_MODE_MISSING};
    if(ioctl(p->fd,UFFDIO_REGISTER,&r))return fail("UFFD register private shmem: %s",strerror(errno));
    p->maps[p->count++]=(struct mapping){.object=o,.address=(uintptr_t)address,.offset=offset,.length=length};return 0;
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
        struct mapping *m=NULL;
        for(size_t i=0;i<p->count;i++)if(address>=p->maps[i].address&&address-p->maps[i].address<p->maps[i].length){m=&p->maps[i];break;}
        if(!m){fail("userfault address outside snapshot mappings");goto fatal;}
        if(cb_store_fill(m->object,m->offset+address-m->address,4096))goto fatal;
        struct uffdio_range range={.start=address,.len=4096};
        if(ioctl(p->fd,UFFDIO_WAKE,&range)){fail("userfault wake failed: %s",strerror(errno));goto fatal;}
    }
fatal:
    /* Never turn missing/corrupt data into zero pages or leave KVM hanging. */
    dprintf(STDERR_FILENO,"CLAWBOX_SNAPSHOT_FATAL: %s\n",cb_store_error());_exit(70);
}
int cb_pager_start(void *handle) {
    struct pager *p=handle;if(p->running)return fail("pager already running");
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
    free(p->maps);free(p);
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
