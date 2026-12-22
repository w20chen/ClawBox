/* Linux unit test. No userfaultfd privileges or real guest mappings needed. */
#include "../native/snapshot_store.c"
#include <assert.h>

static struct uffdio_range calls[8];
static int count, fail_at;

int __wrap_ioctl(int fd, unsigned long request, ...) {
    assert(fd >= 0 && request == UFFDIO_REGISTER);
    va_list args;
    va_start(args, request);
    struct uffdio_register *r = va_arg(args, struct uffdio_register *);
    va_end(args);
    assert(r->mode == UFFDIO_REGISTER_MODE_MISSING && count < 8);
    calls[count++] = r->range;
    if (count == fail_at) { errno = EIO; return -1; }
    return 0;
}

#define PAGE 4096
static struct object objects[3] = {{.size=8*PAGE}, {.size=8*PAGE}, {.size=8*PAGE}};

static struct pager *create(void) {
    struct pager *p = calloc(1, sizeof(*p));
    p->fd = eventfd(0, EFD_CLOEXEC);
    assert(p->fd >= 0);
    p->stop = -1;
    count = fail_at = 0;
    return p;
}

static void add(struct pager *p, uintptr_t page, int source, int offset) {
    assert(!cb_pager_map(p, &objects[source], (void *)(page*PAGE), offset*PAGE, PAGE));
}

int main(void) {
    struct pager *p = create();
    assert(!register_mappings(p) && !count);
    cb_pager_close(p);

    p = create();
    assert(cb_pager_map(p, objects, (void *)(UINTPTR_MAX-PAGE+1), 0, PAGE));
    assert(cb_pager_map(p, objects, (void *)1, 0, PAGE));
    assert(cb_pager_map(p, objects, (void *)PAGE, 0, 0));
    assert(cb_pager_map(p, objects, (void *)PAGE, 0, PAGE+1));
    add(p, 1, 0, 2);
    assert(!register_mappings(p) && count == 1);
    assert(calls[0].start == PAGE && calls[0].len == PAGE);
    assert(cb_pager_map(p, objects, (void *)(2*PAGE), 0, PAGE));
    cb_pager_close(p);

    p = create();
    add(p, 3, 1, 0); add(p, 1, 0, 4); add(p, 4, 0, 1); add(p, 2, 2, 7);
    /* Page 5 is Base, 8..11 are a hole. */
    add(p, 7, 1, 2); add(p, 6, 2, 1); add(p, 12, 0, 3);
    assert(!count && !cb_pager_prefetch(p, (void *)(5*PAGE), PAGE));
    assert(!register_mappings(p) && p->count == 7 && count == 3);
    assert(calls[0].start == PAGE && calls[0].len == 4*PAGE);
    assert(calls[1].start == 6*PAGE && calls[1].len == 2*PAGE);
    assert(calls[2].start == 12*PAGE && calls[2].len == PAGE);
    assert(first_mapping(p, 5*PAGE) == 4);
    assert(p->maps[1].object == &objects[2] && p->maps[1].offset == 7*PAGE);
    cb_pager_close(p);

    p = create();
    add(p, 1, 0, 0); add(p, 1, 1, 0);
    assert(cb_pager_start(p) && !p->running && !count);
    cb_pager_close(p);

    p = create();
    int fd = p->fd;
    add(p, 1, 0, 0); add(p, 3, 1, 0); add(p, 5, 2, 0);
    fail_at = 2;
    assert(cb_pager_start(p) && count == 2 && !p->running);
    assert(fcntl(fd, F_GETFD) == -1 && errno == EBADF);
    assert(cb_pager_start(p) && cb_pager_prefetch(p, (void *)PAGE, PAGE) && count == 2);
    cb_pager_close(p);
    return 0;
}
