#define _POSIX_C_SOURCE 200809L
#include <arpa/inet.h>
#include <errno.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

extern char **environ;
static volatile sig_atomic_t connection;

static void fail(const char *reason) {
    fprintf(stderr, "ClawBox SSH preload unavailable: %s\n", reason);
    exit(125);
}

static void forward(int signum) {
    int saved = errno;
    unsigned char byte = (unsigned char)signum;
    ssize_t sent;
    do {
        sent = write(connection, &byte, 1);
    } while (sent < 0 && errno == EINTR);
    errno = saved;
}

static size_t utf8_width(const unsigned char *text, size_t size) {
    unsigned char first = text[0];
    if (first < 0xc2 || first > 0xf4) return 0;
    size_t width = first < 0xe0 ? 2 : first < 0xf0 ? 3 : 4;
    if (size < width) return 0;
    for (size_t index = 1; index < width; ++index)
        if ((text[index] & 0xc0) != 0x80) return 0;
    if ((first == 0xe0 && text[1] < 0xa0) || (first == 0xed && text[1] >= 0xa0) ||
        (first == 0xf0 && text[1] < 0x90) || (first == 0xf4 && text[1] >= 0x90)) return 0;
    return width;
}

static void json_string(FILE *out, const char *value, size_t size) {
    const unsigned char *text = (const unsigned char *)value;
    fputc('"', out);
    while (size) {
        size_t width = 1;
        if (*text < 0x20 || *text == '"' || *text == '\\') {
            fprintf(out, "\\u%04x", (unsigned)*text);
        } else if (*text < 0x80) {
            fputc(*text, out);
        } else if ((width = utf8_width(text, size))) {
            fwrite(text, 1, width, out);
        } else {
            fprintf(out, "\\udc%02x", (unsigned)*text);
            width = 1;
        }
        text += width;
        size -= width;
    }
    fputc('"', out);
}

static char *invocation(char **args, struct timespec started, size_t *length) {
    char *payload = NULL;
    FILE *out = open_memstream(&payload, length);
    if (!out) fail(strerror(errno));
    fprintf(out, "{\"started\":%lld.%09ld,\"argv\":[", (long long)started.tv_sec, started.tv_nsec);
    for (char **arg = args; *arg; ++arg) {
        if (arg != args) fputc(',', out);
        json_string(out, *arg, strlen(*arg));
    }
    fputs("],\"env\":{", out);
    int comma = 0;
    for (char **entry = environ; *entry; ++entry) {
        const char *sep = strchr(*entry, '=');
        if (!sep) continue;
        if (comma) fputc(',', out);
        comma = 1;
        json_string(out, *entry, sep - *entry);
        fputc(':', out);
        json_string(out, sep + 1, strlen(sep + 1));
    }
    fputs("},\"cwd\":", out);
    char *cwd = NULL;
    for (size_t capacity = 256; ; capacity *= 2) {
        cwd = realloc(cwd, capacity);
        if (!cwd) fail(strerror(errno));
        if (getcwd(cwd, capacity)) break;
        if (errno != ERANGE || capacity > SIZE_MAX / 2) fail(strerror(errno));
    }
    json_string(out, cwd, strlen(cwd));
    free(cwd);
    fputc('}', out);
    if (ferror(out) || fclose(out)) fail("cannot serialize invocation");
    if (*length > 8 * 1024 * 1024) fail("SSH preload invocation exceeds 8 MiB");
    return payload;
}

static void send_all(const char *data, size_t length) {
    while (length) {
        ssize_t count = write(connection, data, length);
        if (count < 0 && errno == EINTR) continue;
        if (count <= 0) fail("cannot send invocation");
        data += count;
        length -= count;
    }
}

static void send_header(uint32_t header) {
    int stdio[] = {STDIN_FILENO, STDOUT_FILENO, STDERR_FILENO};
    union { struct cmsghdr align; unsigned char bytes[CMSG_SPACE(sizeof stdio)]; } control = {0};
    struct iovec vec = {&header, sizeof header};
    struct msghdr msg = {.msg_iov = &vec, .msg_iovlen = 1,
                         .msg_control = control.bytes, .msg_controllen = sizeof control.bytes};
    struct cmsghdr *rights = CMSG_FIRSTHDR(&msg);
    rights->cmsg_level = SOL_SOCKET;
    rights->cmsg_type = SCM_RIGHTS;
    rights->cmsg_len = CMSG_LEN(sizeof stdio);
    memcpy(CMSG_DATA(rights), stdio, sizeof stdio);
    ssize_t sent;
    do {
        sent = sendmsg(connection, &msg, 0);
    } while (sent < 0 && errno == EINTR);
    if (sent <= 0) fail(strerror(errno));
    send_all((const char *)&header + sent, sizeof header - sent);
}

int main(int argc, char **argv) {
    struct timespec started;
    if (clock_gettime(CLOCK_MONOTONIC, &started)) fail(strerror(errno));
    struct sockaddr_un address = {.sun_family = AF_UNIX};
    if (argc < 2 || strlen(argv[1]) >= sizeof address.sun_path) fail("invalid socket path");
    strcpy(address.sun_path, argv[1]);
    struct sigaction action = {.sa_handler = forward};
    sigemptyset(&action.sa_mask);
    sigaddset(&action.sa_mask, SIGINT);
    sigaddset(&action.sa_mask, SIGTERM);
    sigaddset(&action.sa_mask, SIGHUP);
    sigset_t previous;
    if (sigprocmask(SIG_BLOCK, &action.sa_mask, &previous) ||
        sigaction(SIGINT, &action, NULL) || sigaction(SIGTERM, &action, NULL) ||
        sigaction(SIGHUP, &action, NULL) || signal(SIGPIPE, SIG_IGN) == SIG_ERR)
        fail(strerror(errno));
    connection = socket(AF_UNIX, SOCK_STREAM, 0);
    if (connection < 0) fail(strerror(errno));
    if (connection <= STDERR_FILENO) fail("missing stdio descriptor");
    if (connect(connection, (struct sockaddr *)&address, sizeof address)) fail(strerror(errno));
    size_t length;
    char *payload = invocation(argv + 2, started, &length);
    send_header(htonl((uint32_t)length));
    send_all(payload, length);
    free(payload);
    if (sigprocmask(SIG_SETMASK, &previous, NULL)) fail(strerror(errno));
    uint32_t status;
    size_t received = 0;
    while (received < sizeof status) {
        ssize_t count = read(connection, (char *)&status + received, sizeof status - received);
        if (count < 0 && errno == EINTR) continue;
        if (count <= 0) fail("SSH preload connection closed before completion");
        received += count;
    }
    return (int32_t)ntohl(status);
}
