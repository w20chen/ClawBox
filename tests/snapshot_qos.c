#define _GNU_SOURCE
#include <unistd.h>
static ssize_t checked_read(int,void *,size_t,off_t);
#define pread checked_read
#include "../native/snapshot_store.c"
#undef pread
#include <assert.h>
#include <signal.h>
#include <sys/wait.h>

static struct pressure_board *observed;
static int expected;
static ssize_t checked_read(int fd,void *data,size_t bytes,off_t offset) {
    assert(demand_pressure(observed)==(unsigned)expected);
    return pread(fd,data,bytes,offset);
}

static void concurrent_reads(void) {
    int ready[2],release[2];
    assert(!pipe(ready) && !pipe(release));
    pid_t children[3];
    char byte=0;
    for(unsigned index=0;index<3;index++){
        children[index]=fork();
        assert(children[index]>=0);
        if(!children[index]){
            struct pressure_board *board=map_pressure();
            assert(board);
            struct demand_lease lease=demand_begin(board);
            assert(lease.slot && write(ready[1],&byte,1)==1);
            assert(read(release[0],&byte,1)==1);
            demand_end(lease);
            _exit(0);
        }
    }
    for(unsigned index=0;index<3;index++)assert(read(ready[0],&byte,1)==1);
    assert(demand_pressure(observed)==3);
    struct background_io io={.disk=1,.board=observed};
    assert(foreground_pressure(&io)==4 && !pace_background(&io,CB_STORE_BLOCK,NULL,0));
    assert(atomic_load(&observed->yields)==1);
    assert(!kill(children[0],SIGKILL));
    int status;
    assert(waitpid(children[0],&status,0)>0 && WIFSIGNALED(status));
    assert(write(release[1],"12",2)==2);
    for(unsigned index=1;index<3;index++){
        assert(waitpid(children[index],&status,0)>0 && WIFEXITED(status) && !WEXITSTATUS(status));
    }
    assert(demand_pressure(observed)==1);
    struct timespec delay={.tv_sec=QOS_TTL_MS/1000,.tv_nsec=10000000};
    assert(!nanosleep(&delay,NULL) && !demand_pressure(observed));
    close(ready[0]);close(ready[1]);close(release[0]);close(release[1]);
}

int main(void) {
    char *path=realpath(".",NULL), *file=NULL;
    assert(path && !setenv("CB_STORE_QOS_SHM_PATH",path,1) && !map_pressure());
    struct demand_lease local=demand_begin(NULL);
    assert(demand_pressure(NULL)==1);
    demand_end(local);
    assert(!demand_pressure(NULL));
    assert(asprintf(&file,"%s/.qos-pressure.v1",path)>0);
    assert(!setenv("CB_STORE_QOS_SHM_PATH",file,1));
    observed=map_pressure();
    assert(observed);
    concurrent_reads();
    struct demand_lease old=demand_begin(observed);
    assert(old.slot);
    atomic_store(old.slot,1);
    struct demand_lease current=demand_begin(observed);
    assert(current.slot==old.slot);
    old.token=1;
    demand_end(old);
    assert(demand_pressure(observed)==1);
    demand_end(current);
    int fd=open("raw",O_CREAT|O_EXCL|O_RDWR,0600);
    assert(fd>=0 && !ftruncate(fd,2*CB_STORE_BLOCK));
    struct object *raw=cb_store_open_raw("raw");
    assert(raw && raw->pressure);
    struct pager pager={.cache_blocks=CB_PAGER_CACHE_BLOCKS,.decoded=buffer(CB_PAGER_CACHE_BLOCKS*CB_STORE_BLOCK)};
    struct mapping map={.object=raw,.length=raw->size};
    expected=1;
    assert(cached_block(&pager,&map,0,0,4096,0));
    expected=0;
    assert(!demand_pressure(observed) && cached_block(&pager,&map,0,0,4096,0) && pager.hits==1);
    assert(cached_block(&pager,&map,CB_STORE_BLOCK,CB_STORE_BLOCK,CB_STORE_BLOCK+4096,1));
    raw->disk=0;
    assert(!payload_read(raw,pager.decoded,4096,0,NULL,1));
    raw->disk=1;
    expected=1;
    assert(payload_read(raw,pager.decoded,4096,raw->size,NULL,1)<0 && !demand_pressure(observed));
    cb_store_close(raw);
    free(pager.decoded);
    close(fd);
    assert(!unlink("raw") && !munmap(observed,sizeof(*observed)) && !unlink(file));
    free(file);free(path);
    return 0;
}
