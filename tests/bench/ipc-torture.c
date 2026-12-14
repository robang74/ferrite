// SMP IPC & Hang-Hunter Torture Suite for Ferrite OS
// Specifically exercises no-timeout futex requeue, shared multi-waiter epoll,
// concurrent pipe readers / >PIPE_BUF nonblock writers, and AF_UNIX backlog wakeups.
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/futex.h>
#include <poll.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/epoll.h>
#include <sys/socket.h>
#include <sys/syscall.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

static atomic_int g_progress = 0;
static atomic_int g_stop_watchdog = 0;

static int futex_sys(uint32_t *uaddr, int op, uint32_t val,
                     const struct timespec *ts, uint32_t *uaddr2, uint32_t val3) {
    return (int)syscall(SYS_futex, uaddr, op, val, ts, uaddr2, val3);
}

static void *watchdog_fn(void *arg) {
    (void)arg;
    int last = atomic_load(&g_progress);
    int stalled = 0;
    while (!atomic_load(&g_stop_watchdog)) {
        usleep(200000);
        int cur = atomic_load(&g_progress);
        if (cur == last) {
            stalled++;
            if (stalled >= 25) { // 5 seconds with zero progress => real hang!
                fprintf(stderr, "FAIL: watchdog detected hang (progress stuck at %d)\n", cur);
                _exit(99);
            }
        } else {
            last = cur;
            stalled = 0;
        }
    }
    return NULL;
}

// ---------- Test 1: FUTEX_CMP_REQUEUE + timeout ghost-waiter hang hunter ----------
static uint32_t fq1 = 0, fq2 = 0;
static atomic_int fq_done = 0;
static atomic_int fq_requeued_woke = 0;

static void *fq_timed_waiter(void *arg) {
    (void)arg;
    struct timespec ts = { .tv_sec = 0, .tv_nsec = 2000000 }; // 2 ms
    while (!atomic_load(&fq_done)) {
        uint32_t v = __atomic_load_n(&fq1, __ATOMIC_ACQUIRE);
        futex_sys(&fq1, FUTEX_WAIT_PRIVATE, v, &ts, NULL, 0);
        atomic_fetch_add(&g_progress, 1);
    }
    return NULL;
}

static void *fq_inf_waiter(void *arg) {
    int rounds = *(int *)arg;
    for (int i = 0; i < rounds; i++) {
        uint32_t v = __atomic_load_n(&fq1, __ATOMIC_ACQUIRE);
        futex_sys(&fq1, FUTEX_WAIT_PRIVATE, v, NULL, NULL, 0);
        atomic_fetch_add(&fq_requeued_woke, 1);
        atomic_fetch_add(&g_progress, 1);
    }
    return NULL;
}

static void test_futex_requeue(void) {
    printf("[1/4] futex requeue ghost-waiter torture...\n");
    fq1 = 1; fq2 = 1;
    atomic_store(&fq_done, 0);
    atomic_store(&fq_requeued_woke, 0);

    pthread_t tw[3], iw[2];
    int rounds = 40;
    for (int i = 0; i < 3; i++) pthread_create(&tw[i], NULL, fq_timed_waiter, NULL);
    for (int i = 0; i < 2; i++) pthread_create(&iw[i], NULL, fq_inf_waiter, &rounds);

    // Hammer requeue(fq1 -> fq2) and single wakes on fq2 until infinite waiters complete all rounds
    while (atomic_load(&fq_requeued_woke) < rounds * 2) {
        futex_sys(&fq1, FUTEX_CMP_REQUEUE_PRIVATE, 0, (const struct timespec *)16, &fq2, 1);
        usleep(1000);
        // Wake one at a time on fq2: if ghost timed-out waiters lingered in fq2, they'd steal wakes!
        for (int k = 0; k < 4; k++) {
            futex_sys(&fq2, FUTEX_WAKE_PRIVATE, 1, NULL, NULL, 0);
        }
        futex_sys(&fq1, FUTEX_WAKE_PRIVATE, 1, NULL, NULL, 0);
        atomic_fetch_add(&g_progress, 1);
    }
    atomic_store(&fq_done, 1);
    futex_sys(&fq1, FUTEX_WAKE_PRIVATE, 100, NULL, NULL, 0);
    futex_sys(&fq2, FUTEX_WAKE_PRIVATE, 100, NULL, NULL, 0);
    for (int i = 0; i < 3; i++) pthread_join(tw[i], NULL);
    for (int i = 0; i < 2; i++) pthread_join(iw[i], NULL);
    printf("  PASS: futex requeue (%d infinite wakes, 0 hangs)\n", atomic_load(&fq_requeued_woke));
}

// ---------- Test 2: Shared multi-waiter epoll (maxevents=1) + EPOLL_CTL_ADD race ----------
static int ep_shared = -1;
static int ep_pipes[4][2];
static atomic_int ep_received = 0;
static atomic_int ep_target = 600;

static void *ep_waiter(void *arg) {
    (void)arg;
    struct epoll_event ev;
    while (atomic_load(&ep_received) < atomic_load(&ep_target)) {
        int n = epoll_wait(ep_shared, &ev, 1, 500);
        if (n == 1) {
            int rfd = (int)ev.data.u64;
            char ch;
            if (read(rfd, &ch, 1) == 1) {
                atomic_fetch_add(&ep_received, 1);
                atomic_fetch_add(&g_progress, 1);
            }
        }
    }
    return NULL;
}

static void test_shared_epoll(void) {
    printf("[2/4] shared multi-waiter epoll (maxevents=1) torture...\n");
    ep_shared = epoll_create1(EPOLL_CLOEXEC);
    for (int i = 0; i < 4; i++) {
        if (pipe2(ep_pipes[i], O_NONBLOCK | O_CLOEXEC) != 0) { perror("pipe2"); _exit(2); }
        struct epoll_event ev = { .events = EPOLLIN, .data = { .u64 = (uint64_t)ep_pipes[i][0] } };
        epoll_ctl(ep_shared, EPOLL_CTL_ADD, ep_pipes[i][0], &ev);
    }
    atomic_store(&ep_received, 0);
    pthread_t ws[4];
    for (int i = 0; i < 4; i++) pthread_create(&ws[i], NULL, ep_waiter, NULL);

    int total = atomic_load(&ep_target);
    for (int i = 0; i < total; i++) {
        int idx = i & 3;
        char c = 'x';
        if (write(ep_pipes[idx][1], &c, 1) != 1) { perror("write"); _exit(3); }
        if ((i & 31) == 0) {
            // Exercise concurrent EPOLL_CTL_DEL + EPOLL_CTL_ADD while waiters are active
            epoll_ctl(ep_shared, EPOLL_CTL_DEL, ep_pipes[idx][0], NULL);
            struct epoll_event ev = { .events = EPOLLIN, .data = { .u64 = (uint64_t)ep_pipes[idx][0] } };
            epoll_ctl(ep_shared, EPOLL_CTL_ADD, ep_pipes[idx][0], &ev);
        }
        if ((i & 7) == 0) usleep(200);
    }
    for (int i = 0; i < 4; i++) pthread_join(ws[i], NULL);
    for (int i = 0; i < 4; i++) { close(ep_pipes[i][0]); close(ep_pipes[i][1]); }
    close(ep_shared);
    printf("  PASS: shared epoll (%d/%d tokens delivered)\n", atomic_load(&ep_received), total);
}

// ---------- Test 3: Pipe >PIPE_BUF nonblock POLLOUT consistency + concurrent readers ----------
static int p3_fd[2];
static atomic_int p3_writer_closed = 0;
static atomic_int p3_eof_err = 0;
static atomic_int p3_read_total = 0;

static void *p3_reader(void *arg) {
    (void)arg;
    char buf[256];
    for (;;) {
        ssize_t n = read(p3_fd[0], buf, sizeof(buf));
        if (n > 0) {
            atomic_fetch_add(&p3_read_total, (int)n);
            atomic_fetch_add(&g_progress, 1);
        } else if (n == 0) {
            if (!atomic_load(&p3_writer_closed)) {
                atomic_store(&p3_eof_err, 1);
            }
            break;
        } else if (errno != EINTR && errno != EAGAIN) {
            break;
        }
    }
    return NULL;
}

static void test_pipe_nonblock_and_readers(void) {
    printf("[3/4] pipe >PIPE_BUF nonblock + concurrent reader torture...\n");
    int fds[2];
    if (pipe2(fds, O_NONBLOCK | O_CLOEXEC) != 0) { perror("pipe2"); _exit(4); }
    // Fill pipe until 1..4095 bytes remain free
    char chunk[1024];
    memset(chunk, 'A', sizeof(chunk));
    while (write(fds[1], chunk, sizeof(chunk)) == (ssize_t)sizeof(chunk)) {}
    char drain[512];
    if (read(fds[0], drain, sizeof(drain)) != 512) { fprintf(stderr, "FAIL: pipe drain\n"); _exit(5); }
    struct pollfd pfd = { .fd = fds[1], .events = POLLOUT };
    poll(&pfd, 1, 0);
    if (pfd.revents & POLLOUT) {
        char big[8192];
        memset(big, 'B', sizeof(big));
        ssize_t w = write(fds[1], big, sizeof(big));
        if (w <= 0) {
            fprintf(stderr, "FAIL: POLLOUT reported but >PIPE_BUF nonblock write returned %zd (errno=%d)\n", w, errno);
            _exit(6);
        }
    }
    close(fds[0]); close(fds[1]);

    // Concurrent blocking readers on a single pipe (must never see spurious EOF while writer open)
    if (pipe2(p3_fd, O_CLOEXEC) != 0) { perror("pipe2"); _exit(7); }
    atomic_store(&p3_writer_closed, 0);
    atomic_store(&p3_eof_err, 0);
    atomic_store(&p3_read_total, 0);
    pthread_t rs[4];
    for (int i = 0; i < 4; i++) pthread_create(&rs[i], NULL, p3_reader, NULL);
    char msg[64];
    memset(msg, 'Z', sizeof(msg));
    for (int i = 0; i < 256; i++) {
        if (write(p3_fd[1], msg, sizeof(msg)) != 64) { perror("write"); _exit(8); }
        if ((i & 15) == 0) usleep(100);
    }
    atomic_store(&p3_writer_closed, 1);
    close(p3_fd[1]);
    for (int i = 0; i < 4; i++) pthread_join(rs[i], NULL);
    close(p3_fd[0]);
    if (atomic_load(&p3_eof_err)) {
        fprintf(stderr, "FAIL: concurrent pipe reader saw spurious EOF\n");
        _exit(9);
    }
    printf("  PASS: pipe nonblock + concurrent readers (%d bytes, 0 spurious EOF)\n", atomic_load(&p3_read_total));
}

// ---------- Test 4: AF_UNIX full backlog connect() woken by accept() ----------
static struct sockaddr_un uaddr;
static socklen_t uaddr_len;
static atomic_int u_connected = 0;

static void *u_client(void *arg) {
    (void)arg;
    int c = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (c < 0) _exit(10);
    if (connect(c, (struct sockaddr *)&uaddr, uaddr_len) != 0) {
        perror("connect");
        _exit(11);
    }
    char b = 'K';
    (void)write(c, &b, 1);
    close(c);
    atomic_fetch_add(&u_connected, 1);
    atomic_fetch_add(&g_progress, 1);
    return NULL;
}

static void test_unix_backlog(void) {
    printf("[4/4] AF_UNIX backlog saturation wakeup test...\n");
    int srv = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    memset(&uaddr, 0, sizeof(uaddr));
    uaddr.sun_family = AF_UNIX;
    // Abstract namespace socket (zero filesystem cleanup needed)
    const char *name = "ferrite_ipc_torture_backlog";
    uaddr.sun_path[0] = '\0';
    memcpy(uaddr.sun_path + 1, name, strlen(name));
    uaddr_len = (socklen_t)(offsetof(struct sockaddr_un, sun_path) + 1 + strlen(name));
    if (bind(srv, (struct sockaddr *)&uaddr, uaddr_len) != 0) { perror("bind"); _exit(12); }
    if (listen(srv, 2) != 0) { perror("listen"); _exit(13); }

    atomic_store(&u_connected, 0);
    pthread_t cs[8];
    for (int i = 0; i < 8; i++) pthread_create(&cs[i], NULL, u_client, NULL);
    usleep(30000); // Let several clients fill backlog=2 and block in connect()

    for (int i = 0; i < 8; i++) {
        int a = accept4(srv, NULL, NULL, SOCK_CLOEXEC);
        if (a < 0) { perror("accept4"); _exit(14); }
        char b = 0;
        (void)read(a, &b, 1);
        close(a);
        atomic_fetch_add(&g_progress, 1);
    }
    for (int i = 0; i < 8; i++) pthread_join(cs[i], NULL);
    close(srv);
    printf("  PASS: AF_UNIX backlog (%d/8 clients woke and completed)\n", atomic_load(&u_connected));
}

// ---------- Test 5: Concurrent epoll_wait + close() of watched pipes (Phase 3 Arc<File> drop race) ----------
static int ec_epfd;
static atomic_int ec_stop = 0;
static atomic_int ec_iters = 0;

static void *ec_poller(void *arg) {
    (void)arg;
    struct epoll_event evs[16];
    while (!atomic_load(&ec_stop)) {
        int n = epoll_wait(ec_epfd, evs, 16, 1);
        if (n > 0) {
            atomic_fetch_add(&ec_iters, n);
            atomic_fetch_add(&g_progress, 1);
        }
    }
    return NULL;
}

static void *ec_churner(void *arg) {
    (void)arg;
    for (int i = 0; i < 400; i++) {
        int p[2];
        if (pipe2(p, O_NONBLOCK | O_CLOEXEC) != 0) continue;
        struct epoll_event ev = { .events = EPOLLIN | EPOLLOUT, .data.fd = p[0] };
        (void)epoll_ctl(ec_epfd, EPOLL_CTL_ADD, p[0], &ev);
        ev.data.fd = p[1];
        (void)epoll_ctl(ec_epfd, EPOLL_CTL_ADD, p[1], &ev);
        char b = 'x';
        (void)write(p[1], &b, 1);
        // Close BOTH ends WITHOUT EPOLL_CTL_DEL while pollers are mid-Phase-2/3:
        // forces the poller's `polled_stack` to hold the final `Arc<File>` so
        // `File::drop -> Pipe::on_close -> WaitQueue::wake_all -> Epoll::notify_ready`
        // fires on the poller CPU (previously instant self-deadlock on `ep.inner`!).
        close(p[1]);
        close(p[0]);
        atomic_fetch_add(&g_progress, 1);
    }
    return NULL;
}

static void test_epoll_close_race(void) {
    printf("[5/5] epoll_wait + concurrent close() self-deadlock torture...\n");
    ec_epfd = epoll_create1(EPOLL_CLOEXEC);
    if (ec_epfd < 0) { perror("epoll_create1"); _exit(15); }
    atomic_store(&ec_stop, 0);
    atomic_store(&ec_iters, 0);

    pthread_t pollers[4], churners[2];
    for (int i = 0; i < 4; i++) pthread_create(&pollers[i], NULL, ec_poller, NULL);
    for (int i = 0; i < 2; i++) pthread_create(&churners[i], NULL, ec_churner, NULL);
    for (int i = 0; i < 2; i++) pthread_join(churners[i], NULL);
    atomic_store(&ec_stop, 1);
    for (int i = 0; i < 4; i++) pthread_join(pollers[i], NULL);
    close(ec_epfd);
    printf("  PASS: epoll+close race (%d events collected, 0 deadlocks)\n", atomic_load(&ec_iters));
}

int main(void) {
    setvbuf(stdout, NULL, _IONBF, 0);
    pthread_t wd;
    pthread_create(&wd, NULL, watchdog_fn, NULL);

    test_futex_requeue();
    test_shared_epoll();
    test_pipe_nonblock_and_readers();
    test_unix_backlog();
    test_epoll_close_race();

    atomic_store(&g_stop_watchdog, 1);
    pthread_join(wd, NULL);
    printf("ALL IPC TORTURE TESTS PASSED!\n");
    return 0;
}
