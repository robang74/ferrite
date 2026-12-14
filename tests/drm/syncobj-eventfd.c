// cc -O2 -I/usr/include/libdrm tests/drm/syncobj-eventfd.c -o syncobj-eventfd
// Pass a DRM node, e.g. /dev/dri/renderD128. Only private syncobjs are used.
#include <drm.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/eventfd.h>
#include <sys/ioctl.h>
#include <unistd.h>

#define CHECK(expr) do { if (!(expr)) { \
    fprintf(stderr, "FAIL line %d: %s (errno %d)\n", __LINE__, #expr, errno); \
    exit(1); } } while (0)

static void expect(int fd, uint64_t count) {
    struct pollfd p = {.fd = fd, .events = POLLIN};
    CHECK(poll(&p, 1, count ? 500 : 0) == (count ? 1 : 0));
    if (count) {
        uint64_t v;
        CHECK(eventfd_read(fd, &v) == 0 && v == count);
        CHECK(poll(&p, 1, 0) == 0);
    }
}

int main(int argc, char **argv) {
    int drm = open(argc > 1 ? argv[1] : "/dev/dri/card0", O_RDWR);
    CHECK(drm >= 0);
    struct drm_syncobj_eventfd ev = {.fd = -1};
    CHECK(ioctl(drm, DRM_IOCTL_SYNCOBJ_EVENTFD, &ev) == -1 && errno == ENOENT);
    struct drm_syncobj_create obj = {0};
    CHECK(ioctl(drm, DRM_IOCTL_SYNCOBJ_CREATE, &obj) == 0);
    ev.handle = obj.handle;
    CHECK(ioctl(drm, DRM_IOCTL_SYNCOBJ_EVENTFD, &ev) == -1 && errno == EBADF);
    ev.fd = drm;
    CHECK(ioctl(drm, DRM_IOCTL_SYNCOBJ_EVENTFD, &ev) == -1 && errno == EINVAL);
    int e = eventfd(0, EFD_NONBLOCK);
    CHECK(e >= 0);
    ev.fd = e;
    ev.flags = 1;
    CHECK(ioctl(drm, DRM_IOCTL_SYNCOBJ_EVENTFD, &ev) == -1 && errno == EINVAL);
    ev.flags = 0;
    ev.pad = 1;
    CHECK(ioctl(drm, DRM_IOCTL_SYNCOBJ_EVENTFD, &ev) == -1 && errno == EINVAL);
    ev.pad = 0;
    struct drm_syncobj_array one = {.handles = (uintptr_t)&obj.handle, .count_handles = 1};
    CHECK(ioctl(drm, DRM_IOCTL_SYNCOBJ_EVENTFD, &ev) == 0);
    expect(e, 0);
    CHECK(ioctl(drm, DRM_IOCTL_SYNCOBJ_SIGNAL, &one) == 0);
    expect(e, 1);
    CHECK(ioctl(drm, DRM_IOCTL_SYNCOBJ_EVENTFD, &ev) == 0);
    expect(e, 1);
    CHECK(ioctl(drm, DRM_IOCTL_SYNCOBJ_RESET, &one) == 0);

    uint64_t point = 1ULL << 36;
    struct drm_syncobj_timeline_array timeline = {
        .handles = one.handles, .points = (uintptr_t)&point, .count_handles = 1
    };
    ev.point = point + 1;
    CHECK(ioctl(drm, DRM_IOCTL_SYNCOBJ_EVENTFD, &ev) == 0);
    ev.flags = DRM_SYNCOBJ_WAIT_FLAGS_WAIT_AVAILABLE;
    CHECK(ioctl(drm, DRM_IOCTL_SYNCOBJ_EVENTFD, &ev) == 0);
    CHECK(ioctl(drm, DRM_IOCTL_SYNCOBJ_TIMELINE_SIGNAL, &timeline) == 0);
    expect(e, 0);
    point += 2;
    CHECK(ioctl(drm, DRM_IOCTL_SYNCOBJ_TIMELINE_SIGNAL, &timeline) == 0);
    expect(e, 2);
    CHECK(ioctl(drm, DRM_IOCTL_SYNCOBJ_EVENTFD, &ev) == 0);
    expect(e, 1);

    // Exercise wlroots' binary-to-timeline transfer path.
    struct drm_syncobj_create src = {.flags = DRM_SYNCOBJ_CREATE_SIGNALED};
    CHECK(ioctl(drm, DRM_IOCTL_SYNCOBJ_CREATE, &src) == 0);
    ev.point = ++point;
    CHECK(ioctl(drm, DRM_IOCTL_SYNCOBJ_EVENTFD, &ev) == 0);
    expect(e, 0);
    struct drm_syncobj_transfer transfer = {
        .src_handle = src.handle, .dst_handle = obj.handle, .dst_point = point
    };
    CHECK(ioctl(drm, DRM_IOCTL_SYNCOBJ_TRANSFER, &transfer) == 0);
    expect(e, 1);
    struct drm_syncobj_destroy drop_src = {.handle = src.handle};
    CHECK(ioctl(drm, DRM_IOCTL_SYNCOBJ_DESTROY, &drop_src) == 0);

    // Kernel signals can raise the eventfd counter above the userspace limit.
    CHECK(eventfd_write(e, UINT64_MAX - 1) == 0);
    CHECK(ioctl(drm, DRM_IOCTL_SYNCOBJ_EVENTFD, &ev) == 0);
    struct pollfd overflow = {.fd = e, .events = POLLIN};
    CHECK(poll(&overflow, 1, 0) == 1 && (overflow.revents & POLLERR));
    CHECK(eventfd_write(e, 1) == -1 && errno == EAGAIN);
    expect(e, UINT64_MAX);

    // An armed notification must follow the original eventfd, even on fd reuse.
    int saved = dup(e);
    CHECK(saved >= 0);
    ev.point = ++point;
    ev.flags = 0;
    CHECK(ioctl(drm, DRM_IOCTL_SYNCOBJ_EVENTFD, &ev) == 0);
    close(e);
    int replacement = eventfd(0, EFD_NONBLOCK);
    CHECK(replacement == e);
    CHECK(ioctl(drm, DRM_IOCTL_SYNCOBJ_TIMELINE_SIGNAL, &timeline) == 0);
    expect(saved, 1);
    expect(replacement, 0);
    struct drm_syncobj_destroy destroy = {.handle = obj.handle};
    CHECK(ioctl(drm, DRM_IOCTL_SYNCOBJ_DESTROY, &destroy) == 0);
    close(replacement);
    close(saved);
    close(drm);
    puts("PASS syncobj-eventfd");
    return 0;
}
