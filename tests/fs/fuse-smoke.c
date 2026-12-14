// End-to-end FUSE 7.x smoke test for Ferrite OS `/dev/fuse` + `mount -t fuse`.
#define _GNU_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/fuse.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <sys/statfs.h>
#include <unistd.h>

static int g_fuse_fd = -1;
static char g_file_buf[4096];
static size_t g_file_len = 0;
static int g_file_exists = 0;
static int g_saw_init = 0;
static int g_saw_destroy = 0;

static void fill_attr(struct fuse_attr *a, uint64_t ino, uint32_t mode, uint64_t size) {
    memset(a, 0, sizeof(*a));
    a->ino = ino;
    a->mode = mode;
    a->nlink = (mode & S_IFDIR) ? 2 : 1;
    a->size = size;
    a->blksize = 4096;
}

static void send_reply(uint64_t unique, int32_t err, const void *body, size_t body_len) {
    uint8_t buf[65536];
    struct fuse_out_header hdr = {
        .len = (uint32_t)(sizeof(hdr) + body_len),
        .error = err,
        .unique = unique,
    };
    memcpy(buf, &hdr, sizeof(hdr));
    if (body_len > 0) memcpy(buf + sizeof(hdr), body, body_len);
    ssize_t w = write(g_fuse_fd, buf, hdr.len);
    if (w != (ssize_t)hdr.len) {
        fprintf(stderr, "fuse reply write failed: %zd errno=%d\n", w, errno);
    }
}

static void *fuse_server(void *arg) {
    (void)arg;
    uint8_t buf[131072];
    for (;;) {
        ssize_t n = read(g_fuse_fd, buf, sizeof(buf));
        if (n <= 0) break;
        struct fuse_in_header *in = (struct fuse_in_header *)buf;
        uint8_t *argp = buf + sizeof(*in);

        switch (in->opcode) {
        case FUSE_INIT: {
            g_saw_init = 1;
            struct fuse_init_out out;
            memset(&out, 0, sizeof(out));
            out.major = 7;
            out.minor = 31;
            out.max_readahead = 1048576;
            out.max_write = 1048576;
            send_reply(in->unique, 0, &out, sizeof(out));
            break;
        }
        case FUSE_DESTROY:
            g_saw_destroy = 1;
            return NULL;
        case FUSE_FORGET:
            break;
        case FUSE_GETATTR: {
            struct fuse_attr_out out;
            memset(&out, 0, sizeof(out));
            if (in->nodeid == 1) fill_attr(&out.attr, 1, S_IFDIR | 0755, 0);
            else if (in->nodeid == 2 && g_file_exists) fill_attr(&out.attr, 2, S_IFREG | 0644, g_file_len);
            else { send_reply(in->unique, -ENOENT, NULL, 0); break; }
            send_reply(in->unique, 0, &out, sizeof(out));
            break;
        }
        case FUSE_LOOKUP: {
            const char *name = (const char *)argp;
            if (in->nodeid == 1 && g_file_exists && strcmp(name, "hello.txt") == 0) {
                struct fuse_entry_out out;
                memset(&out, 0, sizeof(out));
                out.nodeid = 2;
                fill_attr(&out.attr, 2, S_IFREG | 0644, g_file_len);
                send_reply(in->unique, 0, &out, sizeof(out));
            } else {
                send_reply(in->unique, -ENOENT, NULL, 0);
            }
            break;
        }
        case FUSE_CREATE: {
            struct fuse_create_in *ci = (struct fuse_create_in *)argp;
            const char *name = (const char *)(ci + 1);
            if (in->nodeid == 1 && strcmp(name, "hello.txt") == 0) {
                g_file_exists = 1;
                g_file_len = 0;
                struct { struct fuse_entry_out e; struct fuse_open_out o; } out;
                memset(&out, 0, sizeof(out));
                out.e.nodeid = 2;
                fill_attr(&out.e.attr, 2, S_IFREG | 0644, 0);
                out.o.fh = 42;
                send_reply(in->unique, 0, &out, sizeof(out));
            } else {
                send_reply(in->unique, -EPERM, NULL, 0);
            }
            break;
        }
        case FUSE_OPEN:
        case FUSE_OPENDIR: {
            struct fuse_open_out out;
            memset(&out, 0, sizeof(out));
            out.fh = (in->opcode == FUSE_OPENDIR) ? 99 : 42;
            send_reply(in->unique, 0, &out, sizeof(out));
            break;
        }
        case FUSE_WRITE: {
            struct fuse_write_in *wi = (struct fuse_write_in *)argp;
            const uint8_t *data = (const uint8_t *)(wi + 1);
            size_t end = wi->offset + wi->size;
            if (end > sizeof(g_file_buf)) { send_reply(in->unique, -ENOSPC, NULL, 0); break; }
            memcpy(g_file_buf + wi->offset, data, wi->size);
            if (end > g_file_len) g_file_len = end;
            struct fuse_write_out out = { .size = wi->size, .padding = 0 };
            send_reply(in->unique, 0, &out, sizeof(out));
            break;
        }
        case FUSE_READ: {
            struct fuse_read_in *ri = (struct fuse_read_in *)argp;
            if (ri->offset >= g_file_len) {
                send_reply(in->unique, 0, NULL, 0);
            } else {
                size_t avail = g_file_len - ri->offset;
                if (avail > ri->size) avail = ri->size;
                send_reply(in->unique, 0, g_file_buf + ri->offset, avail);
            }
            break;
        }
        case FUSE_READDIR: {
            struct fuse_read_in *ri = (struct fuse_read_in *)argp;
            if (ri->offset == 0 && g_file_exists) {
                uint8_t dbuf[128];
                memset(dbuf, 0, sizeof(dbuf));
                struct fuse_dirent *de = (struct fuse_dirent *)dbuf;
                const char *nm = "hello.txt";
                de->ino = 2;
                de->off = 1;
                de->namelen = (uint32_t)strlen(nm);
                de->type = DT_REG;
                memcpy(de->name, nm, de->namelen);
                size_t reclen = FUSE_DIRENT_ALIGN(FUSE_NAME_OFFSET + de->namelen);
                send_reply(in->unique, 0, dbuf, reclen);
            } else {
                send_reply(in->unique, 0, NULL, 0);
            }
            break;
        }
        case FUSE_UNLINK: {
            const char *name = (const char *)argp;
            if (in->nodeid == 1 && strcmp(name, "hello.txt") == 0) {
                g_file_exists = 0;
                g_file_len = 0;
                send_reply(in->unique, 0, NULL, 0);
            } else {
                send_reply(in->unique, -ENOENT, NULL, 0);
            }
            break;
        }
        case FUSE_STATFS: {
            struct fuse_statfs_out out;
            memset(&out, 0, sizeof(out));
            out.st.blocks = 1024;
            out.st.bfree = 512;
            out.st.bavail = 512;
            out.st.bsize = 4096;
            send_reply(in->unique, 0, &out, sizeof(out));
            break;
        }
        case FUSE_FLUSH:
        case FUSE_RELEASE:
        case FUSE_RELEASEDIR:
        case FUSE_FSYNC:
            send_reply(in->unique, 0, NULL, 0);
            break;
        default:
            send_reply(in->unique, -ENOSYS, NULL, 0);
            break;
        }
    }
    return NULL;
}

int main(void) {
    setvbuf(stdout, NULL, _IONBF, 0);
    if (mkdir("/tmp/fuse_mnt", 0755) != 0 && errno != EEXIST) { perror("mkdir"); return 1; }
    g_fuse_fd = open("/dev/fuse", O_RDWR | O_CLOEXEC);
    if (g_fuse_fd < 0) { perror("open /dev/fuse"); return 2; }

    char opts[128];
    snprintf(opts, sizeof(opts), "fd=%d,rootmode=40000,user_id=0,group_id=0", g_fuse_fd);
    if (mount("fuse-smoke", "/tmp/fuse_mnt", "fuse.smoke", 0, opts) != 0) {
        perror("mount fuse");
        return 3;
    }

    pthread_t th;
    pthread_create(&th, NULL, fuse_server, NULL);

    // 1. Create + write + read back
    int fd = open("/tmp/fuse_mnt/hello.txt", O_CREAT | O_RDWR, 0644);
    if (fd < 0) { perror("open create"); return 4; }
    const char *msg = "Hello from Ferrite FUSE SMB3 layer!";
    if (write(fd, msg, strlen(msg)) != (ssize_t)strlen(msg)) { perror("write"); return 5; }
    close(fd);

    fd = open("/tmp/fuse_mnt/hello.txt", O_RDONLY);
    if (fd < 0) { perror("open read"); return 6; }
    char rbuf[128] = {0};
    ssize_t rn = read(fd, rbuf, sizeof(rbuf) - 1);
    close(fd);
    if (rn != (ssize_t)strlen(msg) || strcmp(rbuf, msg) != 0) {
        fprintf(stderr, "FAIL: read mismatch '%s'\n", rbuf);
        return 7;
    }

    // 2. stat + readdir + statfs
    struct stat st;
    if (stat("/tmp/fuse_mnt/hello.txt", &st) != 0 || (size_t)st.st_size != strlen(msg)) {
        fprintf(stderr, "FAIL: stat size=%lld\n", (long long)st.st_size);
        return 8;
    }
    DIR *d = opendir("/tmp/fuse_mnt");
    if (!d) { perror("opendir"); return 9; }
    int found = 0;
    struct dirent *de;
    while ((de = readdir(d)) != NULL) {
        if (strcmp(de->d_name, "hello.txt") == 0) found = 1;
    }
    closedir(d);
    if (!found) { fprintf(stderr, "FAIL: readdir missing hello.txt\n"); return 10; }

    struct statfs sfs;
    if (statfs("/tmp/fuse_mnt", &sfs) != 0 || sfs.f_type != 0x65735546) {
        fprintf(stderr, "FAIL: statfs f_type=0x%lx\n", (unsigned long)sfs.f_type);
        return 11;
    }

    // 3. unlink + clean umount
    if (unlink("/tmp/fuse_mnt/hello.txt") != 0) { perror("unlink"); return 12; }
    if (umount("/tmp/fuse_mnt") != 0) { perror("umount"); return 13; }
    close(g_fuse_fd);
    pthread_join(th, NULL);

    printf("FUSE_SMOKE_PASS init=%d destroy=%d\n", g_saw_init, g_saw_destroy);
    return (g_saw_init && g_saw_destroy) ? 0 : 14;
}
