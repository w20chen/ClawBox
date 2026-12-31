#define _GNU_SOURCE
#include <unistd.h>
static ssize_t measured_pread(int,void *,size_t,off_t);
#define pread measured_pread
#include "../native/snapshot_store.c"
#undef pread
#include <assert.h>

enum { PAGE=CB_STORE_ALIGN, BLOCK=CB_STORE_BLOCK };
static _Thread_local int writer;
static int copies, wakes, reads, partial, short_read;
static size_t bytes_read;
static uintptr_t wake_order[2*FAULT_BATCH];

long __wrap_syscall(long number, ...) {
    int descriptors[2];
    assert(number==SYS_userfaultfd && !pipe2(descriptors,O_NONBLOCK|O_CLOEXEC));
    writer=descriptors[1];
    return descriptors[0];
}

static ssize_t measured_pread(int fd,void *data,size_t size,off_t offset) {
    assert(!((uintptr_t)data%PAGE) && !(size%PAGE) && !(offset%PAGE));
    reads++;
    if(short_read)return 1;
    bytes_read+=size;
    return pread(fd,data,size,offset);
}

int __wrap_ioctl(int fd,unsigned long request,...) {
    assert(fd>=0);
    if(request==UFFDIO_API || request==UFFDIO_REGISTER)return 0;
    va_list args;
    va_start(args,request);
    if(request==UFFDIO_WAKE){
        struct uffdio_range *range=va_arg(args,struct uffdio_range *);
        assert(range->len==PAGE && wakes<2*FAULT_BATCH);
        wake_order[wakes++]=range->start;
        va_end(args);
        return 0;
    }
    assert(request==UFFDIO_COPY);
    struct uffdio_copy *copy=va_arg(args,struct uffdio_copy *);
    va_end(args);
    copies++;
    if(partial && copy->len>PAGE){
        memcpy((void *)(uintptr_t)copy->dst,(void *)(uintptr_t)copy->src,PAGE);
        copy->copy=PAGE;
        errno=partial;
        return -1;
    }
    if(partial && *(unsigned char *)(uintptr_t)copy->dst){errno=EEXIST;return -1;}
    memcpy((void *)(uintptr_t)copy->dst,(void *)(uintptr_t)copy->src,copy->len);
    return 0;
}

static void destroy(struct pager *pager) {
    cb_pager_close(pager);
    assert(!close(writer));
}

static void test_clock(struct object *source,struct object *other) {
    struct pager *pager=cb_pager_create();
    assert(pager && !((uintptr_t)pager->decoded%PAGE));
    struct mapping map={.object=source,.length=source->size},alias={.object=other,.length=other->size};
    for(unsigned index=0;index<CB_PAGER_CACHE_BLOCKS;index++){
        uint64_t base=index*BLOCK;
        unsigned char *data=cached_block(pager,&map,base,base,base+PAGE,0);
        assert(data && data[0]==(unsigned char)(index*16+1));
    }
    assert(pager->misses==CB_PAGER_CACHE_BLOCKS);
    assert(*cached_block(pager,&alias,0,0,PAGE,0)==99);
    assert(pager->slots[0].object==other && pager->slots[0].valid_len==PAGE);
    if(CB_PAGER_CACHE_BLOCKS>2){
        assert(*cached_block(pager,&map,BLOCK,BLOCK,BLOCK+PAGE,0)==17);
        assert(pager->hits==1);
        assert(*cached_block(pager,&map,0,0,PAGE,0)==1);
        assert(pager->slots[1].block==1 && pager->slots[2].block==0);
    }
    assert(!cached_block(pager,&alias,0,0,2*PAGE,0));
    destroy(pager);
}

static void test_batch(struct object *source,int error) {
    _Atomic uint64_t legacy[FAULT_WORDS]={0},profile[CB_PROFILE_WORDS]={0},seen[4]={0};
    source->faults=legacy;
    source->profile=profile;
    source->seen=seen;
    atomic_init(&source->recorded,0);
    struct pager *pager=cb_pager_create();
    unsigned char *view=buffer(BLOCK);
    assert(pager && view);
    memset(view,0,BLOCK);
    if(error)view[PAGE]=200;
    assert(!cb_pager_map(pager,source,view,0,BLOCK) && !register_mappings(pager));
    assert(!drain_faults(pager));
    struct uffd_msg messages[FAULT_BATCH+1]={0};
    for(unsigned index=0;index<=FAULT_BATCH;index++){
        messages[index].event=UFFD_EVENT_PAGEFAULT;
        messages[index].arg.pagefault.address=(uintptr_t)view+(index*PAGE+37)%BLOCK;
    }
    assert(write(writer,messages,sizeof(messages))==sizeof(messages));
    reads=copies=wakes=0;
    partial=error;
    assert(!drain_faults(pager) && wakes==FAULT_BATCH);
    assert(reads==1 && pager->hits==FAULT_BATCH-1 && pager->misses==1);
    assert(legacy[DEMAND_COUNT]==FAULT_BATCH && legacy[DEMAND_READ]==BLOCK);
    assert(profile[CB_PROFILE_HITS]==FAULT_BATCH-1 && profile[CB_PROFILE_MISSES]==1);
    assert(profile[CB_PROFILE_UNIQUE]==1 && profile[CB_PROFILE_COPY_BYTES]==(error?BLOCK-PAGE:BLOCK));
    assert(!legacy[PREFETCH_COUNT] && !profile[CB_PROFILE_STRIDE+CB_PROFILE_COPY_BYTES]);
    assert(copies==(error?16:1));
    for(unsigned index=0;index<16;index++){
        assert(wake_order[index]==(uintptr_t)view+index*PAGE);
        assert(view[index*PAGE]==(error && index==1?200:index+1));
    }
    assert(!drain_faults(pager) && wakes==FAULT_BATCH+1 && reads==1);
    partial=0;
    messages[0].arg.pagefault.address=(uintptr_t)view+BLOCK;
    assert(write(writer,messages,sizeof(*messages))==sizeof(*messages) && drain_faults(pager)<0);
    messages[0].event=UFFD_EVENT_FORK;
    assert(write(writer,messages,sizeof(*messages))==sizeof(*messages) && drain_faults(pager)<0);
    assert(write(writer,messages,1)==1 && drain_faults(pager)<0);
    destroy(pager);
    source->faults=NULL;
    source->profile=NULL;
    source->seen=NULL;
    free(view);
}

static void test_sparse(struct object *source) {
    struct pager *pager=cb_pager_create();
    unsigned char *view=buffer(4*BLOCK);
    assert(pager && view);
    assert(!cb_pager_map(pager,source,view,15*PAGE,PAGE));
    assert(!cb_pager_map(pager,source,view+PAGE,BLOCK+15*PAGE,PAGE));
    assert(!cb_pager_map(pager,source,view+2*PAGE,BLOCK+13*PAGE,PAGE));
    assert(!cb_pager_map(pager,source,view+BLOCK,2*BLOCK,BLOCK));
    assert(!cb_pager_map(pager,source,view+2*BLOCK,source->size-2*PAGE,2*PAGE));
    reads=bytes_read=0;
    assert(!cb_pager_prefetch(pager,view,3*PAGE));
    assert(reads==2 && bytes_read==4*PAGE && view[0]==16 && view[PAGE]==32 && view[2*PAGE]==30);
    assert(!cb_pager_prefetch(pager,view+BLOCK,PAGE) && bytes_read==4*PAGE+BLOCK);
    assert(!cb_pager_prefetch(pager,view+2*BLOCK,2*PAGE) && bytes_read==6*PAGE+BLOCK);
    assert(pager->slots[pager->recent].valid_len==2*PAGE);
    destroy(pager);
    pager=cb_pager_create();
    assert(pager && !cb_pager_map(pager,source,view,0,BLOCK));
    short_read=1;
    assert(cb_pager_prefetch(pager,view,PAGE)<0 && !pager->slots[0].object);
    short_read=0;
    assert(!cb_pager_prefetch(pager,view,PAGE) && pager->misses==2);
    destroy(pager);
    free(view);
}

static void *lifecycle(void *unused) {
    for(int iteration=0;iteration<24;iteration++){
        struct pager *pager=cb_pager_create();
        assert(pager && !cb_pager_start(pager) && cb_pager_start(pager)<0);
        destroy(pager);
    }
    return unused;
}

static void test_fragmented_demand(struct object *source) {
    struct pager *pager=cb_pager_create();
    unsigned char *view=buffer(2*BLOCK);
    assert(pager && view);
    memset(view,99,2*BLOCK);
    assert(!cb_pager_map(pager,source,view,0,2*PAGE));
    assert(!cb_pager_map(pager,source,view+13*PAGE,13*PAGE,5*PAGE));
    assert(!register_mappings(pager));
    struct uffdio_range covered={0};
    reads=bytes_read=wakes=0;
    assert(!service_fault(pager,(uintptr_t)view+PAGE,&covered,0));
    assert(!service_fault(pager,(uintptr_t)view+14*PAGE,&covered,0));
    assert(!service_fault(pager,(uintptr_t)view+BLOCK,&covered,0));
    assert(reads==3 && bytes_read==7*PAGE);
    for(unsigned index=0;index<32;index++)
        assert(view[index*PAGE]==(index<2 || (index>=13 && index<18)?index+1:99));
    destroy(pager);
    free(view);
}

int main(void) {
    assert(!setenv("CB_PAGER_CACHE_BLOCKS","128",1));
    struct pager *pager=cb_pager_create();
    assert(pager && pager->cache_blocks==128);
    destroy(pager);
    assert(!setenv("CB_PAGER_CACHE_BLOCKS","129",1) && cache_blocks()==CB_PAGER_CACHE_BLOCKS);
    assert(!setenv("CB_PAGER_CACHE_BLOCKS","0",1) && cache_blocks()==CB_PAGER_CACHE_BLOCKS);
    assert(!setenv("CB_PAGER_CACHE_BLOCKS","2x",1) && cache_blocks()==CB_PAGER_CACHE_BLOCKS);
    assert(!unsetenv("CB_PAGER_CACHE_BLOCKS"));
    _Alignas(PAGE) unsigned char page[PAGE];
    int file=open("source",O_RDWR|O_CREAT|O_EXCL,0600);
    assert(file>=0 && !unlink("source"));
    for(unsigned index=0;index<CACHE_LIMIT*16+2;index++){
        memset(page,index+1,sizeof(page));
        assert(write(file,page,PAGE)==PAGE);
    }
    struct object source={.source=file,.size=CACHE_LIMIT*BLOCK+2*PAGE,.raw_source=1};
    struct object other={.source=memfd_create("other",MFD_CLOEXEC),.size=PAGE,.raw_source=1};
    memset(page,99,sizeof(page));
    assert(other.source>=0 && write(other.source,page,PAGE)==PAGE);
    test_clock(&source,&other);
    test_batch(&source,0);
    test_batch(&source,EAGAIN);
    test_batch(&source,EEXIST);
    test_sparse(&source);
    assert(!fcntl(file,F_SETFL,O_DIRECT));
    test_sparse(&source);
    test_fragmented_demand(&source);
    close(file);
    close(other.source);
    pthread_t threads[4];
    for(unsigned index=0;index<4;index++)assert(!pthread_create(&threads[index],NULL,lifecycle,NULL));
    for(unsigned index=0;index<4;index++)assert(!pthread_join(threads[index],NULL));
    return 0;
}
