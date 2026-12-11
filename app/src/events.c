#include "events.h"

#include <assert.h>
#ifdef __linux__
# include <stdatomic.h>
# include <unistd.h>
#endif

#include "util/log.h"
#include "util/thread.h"

static sc_mutex mutex;
static bool stopped;

#ifdef __linux__
static atomic_int wakeup_fd = -1;
static atomic_bool frame_wakeup_pending = false;
static atomic_bool runnable_wakeup_pending = false;

static inline void
sc_event_wakeup_signal(void) {
    int fd = atomic_load_explicit(&wakeup_fd, memory_order_acquire);
    if (fd >= 0) {
        uint64_t one = 1;
        ssize_t r = write(fd, &one, sizeof(one));
        (void) r;
    }
}

void
sc_event_wakeup_set_fd(int fd) {
    atomic_store_explicit(&frame_wakeup_pending, false, memory_order_relaxed);
    atomic_store_explicit(&runnable_wakeup_pending, false,
                          memory_order_relaxed);
    atomic_store_explicit(&wakeup_fd, fd, memory_order_release);
}

bool
sc_event_wakeup_notify_frame(void) {
    int fd = atomic_load_explicit(&wakeup_fd, memory_order_acquire);
    if (fd < 0) {
        return false;
    }
    atomic_store_explicit(&frame_wakeup_pending, true, memory_order_release);
    uint64_t one = 1;
    ssize_t r = write(fd, &one, sizeof(one));
    (void) r;
    return true;
}

bool
sc_event_wakeup_consume_frame(void) {
    return atomic_exchange_explicit(&frame_wakeup_pending, false,
                                    memory_order_acq_rel);
}

bool
sc_event_wakeup_consume_runnable(void) {
    return atomic_exchange_explicit(&runnable_wakeup_pending, false,
                                    memory_order_acq_rel);
}
#endif

bool
sc_push_event_impl(uint32_t type, void *ptr, const char *name) {
    SDL_Event event = {
        .user = {
            .type = type,
            .data1 = ptr,
        }
    };
    bool ok = SDL_PushEvent(&event);
    if (!ok) {
        LOGE("Could not post %s event: %s", name, SDL_GetError());
        return false;
    }

#ifdef __linux__
    sc_event_wakeup_signal();
#endif
    return true;
}

bool
sc_dequeue_event(uint32_t type, SDL_Event *event) {
    return SDL_PeepEvents(event, 1, SDL_GETEVENT, type, type) == 1;
}

bool
sc_main_thread_init(void) {
    stopped = false;
    return sc_mutex_init(&mutex);
}

void
sc_main_thread_destroy(void) {
    sc_mutex_destroy(&mutex);
}

bool
sc_run_on_main_thread(sc_runnable_fn run, void *userdata, bool wait_complete) {
    assert(!sc_thread_is_main());

    sc_mutex_lock(&mutex);
    if (stopped) {
        sc_mutex_unlock(&mutex);
        return false;
    }
    bool ok = SDL_RunOnMainThread(run, userdata, wait_complete);
    sc_mutex_unlock(&mutex);
    if (!ok) {
        LOGW("Could not run on main thread: %s", SDL_GetError());
        return false;
    }

#ifdef __linux__
    atomic_store_explicit(&runnable_wakeup_pending, true, memory_order_release);
    sc_event_wakeup_signal();
#endif
    return true;
}

void
sc_main_thread_stop(void) {
    sc_mutex_lock(&mutex);
    stopped = true;
    sc_mutex_unlock(&mutex);

    // Run all remaining runnables on the main thread
    SDL_PumpEvents();
}
