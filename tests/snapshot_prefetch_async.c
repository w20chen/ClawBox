#define _GNU_SOURCE
#include <assert.h>
#include <stdatomic.h>
#include <unistd.h>
#include <sys/ioctl.h>
static ssize_t test_read(int,void *,size_t,off_t);
static int test_ioctl(int,unsigned long,...);
#define pread test_read
#define ioctl test_ioctl
#include "../native/snapshot_store.c"
#undef pread
#undef ioctl

enum { PAGE=CB_STORE_ALIGN, BLOCK=CB_STORE_BLOCK, HOT=128, COLD=64, ROUNDS=61 };
static atomic_int stall, entered, attempts, retry, exists;
static atomic_uint reads;
static atomic_uintptr_t target;

static ssize_t test_read(int fd,void *data,size_t bytes,off_t offset) {
    atomic_fetch_add(&reads,1);
    if(atomic_exchange(&stall,0)){
        atomic_store(&entered,1);
        while(atomic_load(&entered))usleep(50);
    }
    return pread(fd,data,bytes,offset);
}

static int test_ioctl(int fd,unsigned long command,...) {
    va_list args;
    va_start(args,command);
    void *arg=va_arg(args,void *);
    va_end(args);
    if(command!=UFFDIO_COPY)return ioctl(fd,command,arg);
    struct uffdio_copy *copy=arg;
    if(copy->dst==target){
        atomic_fetch_add(&attempts,1);
        if(atomic_exchange(&retry,0)){errno=EAGAIN;return -1;}
    }
    int result=ioctl(fd,command,arg);
    if(result && errno==EEXIST)atomic_fetch_add(&exists,1);
    return result;
}

static struct cb_prefetch_stats_v1 stats(struct pager *pager) {
    struct cb_prefetch_stats_v1 result;
    assert(!cb_pager_stats_v1(pager,&result));
    return result;
}

static unsigned char *mapping(struct pager *pager,struct object *object) {
    unsigned char *view=mmap(NULL,object->size,PROT_READ|PROT_WRITE,MAP_PRIVATE|MAP_ANONYMOUS,-1,0);
    assert(pager && view!=MAP_FAILED);
    assert(!cb_pager_map(pager,object,view,0,object->size));
    return view;
}

static void *guest_write(void *address) {
    volatile unsigned char *page=address;
    *page=213;
    return NULL;
}

static void *cancel(void *handle) {
    assert(!cb_pager_cancel_v1(handle));
    assert(!cb_pager_drain_v1(handle));
    return NULL;
}

static void stress(struct object *object) {
    struct pager *pager=cb_pager_create();
    unsigned char *view=mapping(pager,object);
    assert(!cb_pager_enqueue_v1(pager,view,4*BLOCK));
    assert(cb_pager_arm_v1(pager)<0);
    assert(!cb_pager_start(pager));
    assert(cb_pager_enqueue_v1(pager,view,PAGE)<0);
    atomic_store(&reads,0);
    usleep(2000);
    assert(!atomic_load(&reads) && !stats(pager).completed);
    struct demand_lease lease=demand_begin(object->pressure);
    assert(!cb_pager_arm_v1(pager));
    uint64_t initial=atomic_load(&object->pressure->yields);
    while(atomic_load(&object->pressure->yields)==initial)usleep(50);
    assert(stats(pager).yields);
    assert(!atomic_load(&reads));
    atomic_store(&stall,1);
    demand_end(lease);
    while(!atomic_load(&entered))usleep(50);
    pthread_t guest;
    assert(!pthread_create(&guest,NULL,guest_write,view));
    while(!stats(pager).promotions)usleep(50);
    volatile unsigned char *guest_memory=view;
    guest_memory[BLOCK]=201;
    while(!object->faults[DEMAND_COUNT])usleep(50);
    assert(guest_memory[BLOCK+PAGE]==2 && atomic_load(&reads)==2);
    target=(uintptr_t)view+2*BLOCK;
    atomic_store(&retry,1);
    atomic_store(&entered,0);
    assert(!pthread_join(guest,NULL));
    while(stats(pager).completed<4)usleep(50);
    assert(view[0]==213 && view[PAGE]==1 && view[BLOCK]==201);
    assert(stats(pager).promotions==2 && atomic_load(&reads)==4);
    assert(atomic_load(&attempts)==2 && stats(pager).copied_bytes==2*BLOCK);
    assert(object->faults[DEMAND_COUNT]==2 && object->faults[PREFETCH_COUNT]==2);
    assert(object->faults[1]==BLOCK+1 && object->faults[2]==1 && !object->faults[3]);
    assert(object->profile[CB_PROFILE_COPY_BYTES]==2*BLOCK);
    assert(object->profile[CB_PROFILE_STRIDE+CB_PROFILE_COPY_BYTES]==2*BLOCK);
    assert(!stats(pager).errors);
    cb_pager_close(pager);
    assert(!munmap(view,object->size));
    target=0;

    pager=cb_pager_create();
    view=mapping(pager,object);
    object->index[0].checksum^=1;
    assert(!cb_pager_prefetch(pager,view+BLOCK+PAGE,PAGE));
    assert(!cb_pager_enqueue_v1(pager,view,2*BLOCK));
    assert(!cb_pager_start(pager));
    view[BLOCK+PAGE]=211;
    assert(!cb_pager_arm_v1(pager));
    while(stats(pager).completed<2)usleep(50);
    assert(stats(pager).errors==1 && stats(pager).copied_bytes==BLOCK-PAGE);
    assert(atomic_load(&exists)>0 && view[BLOCK+PAGE]==211 && view[BLOCK]==2);
    assert(view[2*BLOCK]==3);
    cb_pager_close(pager);
    object->index[0].checksum^=1;
    assert(!munmap(view,object->size));

    for(unsigned iteration=0;iteration<100;iteration++){
        pager=cb_pager_create();
        view=mapping(pager,object);
        assert(!cb_pager_enqueue_v1(pager,view,HOT*BLOCK));
        assert(!cb_pager_start(pager));
        if(iteration%3)assert(!cb_pager_arm_v1(pager));
        assert(!pthread_create(&guest,NULL,guest_write,view));
        pthread_t closer;
        assert(!pthread_create(&closer,NULL,cancel,pager));
        cancel(pager);
        assert(!pthread_join(closer,NULL) && !pthread_join(guest,NULL));
        assert(view[0]==213 && stats(pager).state==CB_PREFETCH_CLOSED);
        assert(cb_pager_arm_v1(pager)<0 && view[HOT*BLOCK]==HOT+1);
        cb_pager_close(pager);
        assert(!munmap(view,object->size));
    }
    puts("real UFFD: gate, pressure, promotion, partial copy, isolation, 100 teardown races passed");
}

static int compare_ns(const void *left,const void *right) {
    uint64_t lhs=*(const uint64_t *)left,rhs=*(const uint64_t *)right;
    return (lhs>rhs)-(lhs<rhs);
}

static void benchmark(struct object *object) {
    uint64_t blocked[2][ROUNDS],total[2][ROUNDS],fault[2][COLD*ROUNDS];
    for(unsigned round=0;round<ROUNDS;round++)for(unsigned mode=0;mode<2;mode++){
        int background=(round+mode)%2;
        struct pager *pager=cb_pager_create();
        unsigned char *view=mapping(pager,object);
        uint64_t start=monotonic_ns();
        assert(!(background?cb_pager_enqueue_v1:cb_pager_prefetch)(pager,view,HOT*BLOCK));
        assert(!cb_pager_start(pager));
        blocked[background][round]=monotonic_ns()-start;
        if(background)assert(!cb_pager_arm_v1(pager));
        for(unsigned index=0;index<COLD;index++){
            if(index%8==0){
                uint64_t until=monotonic_ns()+4000000;
                while(monotonic_ns()<until)atomic_signal_fence(memory_order_seq_cst);
            }
            uint64_t before=monotonic_ns();
            unsigned block=HOT+(index*37)%COLD;
            assert(view[block*BLOCK]==block+1);
            fault[background][round*COLD+index]=monotonic_ns()-before;
        }
        if(background){
            while(stats(pager).completed<HOT)usleep(50);
            assert(stats(pager).copied_bytes==HOT*BLOCK && !stats(pager).errors);
        }
        for(unsigned index=0;index<HOT;index++)assert(view[index*BLOCK]==index+1);
        total[background][round]=monotonic_ns()-start;
        cb_pager_close(pager);
        assert(!munmap(view,object->size));
    }
    for(unsigned mode=0;mode<2;mode++){
        qsort(blocked[mode],ROUNDS,sizeof(uint64_t),compare_ns);
        qsort(total[mode],ROUNDS,sizeof(uint64_t),compare_ns);
        qsort(fault[mode],ROUNDS*COLD,sizeof(uint64_t),compare_ns);
        printf("%s blocked_ms=%.3f fault_p50_us=%.2f fault_p99_us=%.2f total_ms=%.3f\n",
            mode?"async":"sync",blocked[mode][ROUNDS/2]/1e6,fault[mode][ROUNDS*COLD/2]/1e3,
            fault[mode][ROUNDS*COLD*99/100]/1e3,total[mode][ROUNDS/2]/1e6);
    }
}

int main(int argc,char **argv) {
    alarm(60);
    int source=open("input",O_CREAT|O_EXCL|O_WRONLY,0600);
    assert(source>=0);
    unsigned char data[BLOCK];
    for(unsigned index=0;index<HOT+COLD;index++){
        memset(data,index+1,BLOCK);
        assert(write(source,data,BLOCK)==BLOCK);
    }
    assert(!close(source));
    assert(!cb_store_pack("input","packed",1));
    assert(!unlink("input"));
    struct object *object=cb_store_open("packed");
    assert(object && object->disk && object->index[0].encoding==BLOCK_ZSTD);
    assert(!unlink("packed"));
    if(argc==2 && !strcmp(argv[1],"bench"))benchmark(object);
    else {
        _Atomic uint64_t faults[PACKED_WORDS]={0},profile[CB_PROFILE_WORDS]={0},seen[6]={0};
        object->faults=faults;object->profile=profile;object->seen=seen;
        assert(object->pressure);
        stress(object);
        object->faults=NULL;object->profile=NULL;object->seen=NULL;
    }
    cb_store_close(object);
    return 0;
}
