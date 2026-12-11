#include "audio_player.h"

#include <math.h>
#include <stdlib.h>

#include "events.h"
#include "util/log.h"
#include "util/memory.h"
#include "SDL3/SDL_hints.h"

/** Downcast frame_sink to sc_audio_player */
#define DOWNCAST(SINK) container_of(SINK, struct sc_audio_player, frame_sink)

#define SC_SDL_SAMPLE_FMT SDL_AUDIO_F32LE
// Half of a 16-bit PCM LSB (1/32768 ~= 3.05e-5); safely above Opus silence floor
#define SC_AUDIO_SILENCE_THRESHOLD_F32 1.5e-5f

static bool
sc_audio_player_is_frame_silent(const AVFrame *frame) {
    int nb_samples = frame->nb_samples;
    int nb_channels = frame->ch_layout.nb_channels;
    if (nb_samples <= 0 || nb_channels <= 0) {
        return true;
    }

    switch (frame->format) {
        case AV_SAMPLE_FMT_FLTP:
            for (int ch = 0; ch < nb_channels; ++ch) {
                const float *p = (const float *) frame->data[ch];
                for (int i = 0; i < nb_samples; ++i) {
                    if (fabsf(p[i]) > SC_AUDIO_SILENCE_THRESHOLD_F32) {
                        return false;
                    }
                }
            }
            return true;
        case AV_SAMPLE_FMT_FLT: {
            const float *p = (const float *) frame->data[0];
            size_t total = (size_t) nb_samples * (size_t) nb_channels;
            for (size_t i = 0; i < total; ++i) {
                if (fabsf(p[i]) > SC_AUDIO_SILENCE_THRESHOLD_F32) {
                    return false;
                }
            }
            return true;
        }
        case AV_SAMPLE_FMT_S16: {
            const int16_t *p = (const int16_t *) frame->data[0];
            size_t total = (size_t) nb_samples * (size_t) nb_channels;
            for (size_t i = 0; i < total; ++i) {
                if (p[i] != 0) {
                    return false;
                }
            }
            return true;
        }
        case AV_SAMPLE_FMT_S16P:
            for (int ch = 0; ch < nb_channels; ++ch) {
                const int16_t *p = (const int16_t *) frame->data[ch];
                for (int i = 0; i < nb_samples; ++i) {
                    if (p[i] != 0) {
                        return false;
                    }
                }
            }
            return true;
        default:
            return false;
    }
}

static void SDLCALL
sc_audio_player_stream_callback(void *userdata, SDL_AudioStream *stream,
                                int additional_amount, int total_amount) {
    (void) total_amount;

    struct sc_audio_player *ap = userdata;

    size_t len = additional_amount;
    assert(len % ap->audioreg.sample_size == 0);

    uint32_t total_read = 0;
    uint32_t total_req = 0;

    // The requested amount may exceed the internal aout_buffer size.
    // In this (unlikely) case, send the data to the stream in multiple chunks.
    while (len) {
        size_t chunk_size = MIN(ap->aout_buffer_size, len);
        uint32_t out_samples = chunk_size / ap->audioreg.sample_size;
        total_req += out_samples;
        total_read += sc_audio_regulator_pull(&ap->audioreg, ap->aout_buffer,
                                              out_samples);

        assert(chunk_size <= len);
        len -= chunk_size;
        bool ok =
            SDL_PutAudioStreamData(stream, ap->aout_buffer, chunk_size);
        if (!ok) {
            LOGW("Audio stream error: %s", SDL_GetError());
            return;
        }
    }

    if (!ap->keep_open) {
        if (total_read > 0) {
            atomic_store_explicit(&ap->empty_samples, 0, memory_order_relaxed);
        } else {
            uint32_t prev = atomic_fetch_add_explicit(&ap->empty_samples,
                                                      total_req,
                                                      memory_order_relaxed);
            if (prev + total_req >= ap->idle_threshold_samples) {
                if (!atomic_exchange_explicit(&ap->idle_event_posted, true,
                                              memory_order_acq_rel)) {
                    sc_push_event(SC_EVENT_AUDIO_IDLE);
                }
            }
        }
    }
}

static bool
sc_audio_player_open_stream_locked(struct sc_audio_player *ap) {
    assert(!ap->stream);

    atomic_store_explicit(&ap->empty_samples, 0, memory_order_relaxed);
    atomic_store_explicit(&ap->idle_event_posted, false, memory_order_release);

    ap->stream = SDL_OpenAudioDeviceStream(SDL_AUDIO_DEVICE_DEFAULT_PLAYBACK,
                                           &ap->spec,
                                           sc_audio_player_stream_callback, ap);
    if (!ap->stream) {
        LOGE("Could not open audio device: %s", SDL_GetError());
        return false;
    }

    ap->device = SDL_GetAudioStreamDevice(ap->stream);
    assert(ap->device);

    bool ok = SDL_ResumeAudioDevice(ap->device);
    if (!ok) {
        LOGE("Could not resume audio device: %s", SDL_GetError());
        SDL_DestroyAudioStream(ap->stream);
        ap->stream = NULL;
        ap->device = 0;
        return false;
    }

    return true;
}

static void
sc_audio_player_close_stream_locked(struct sc_audio_player *ap) {
    if (!ap->stream) {
        return;
    }
    assert(ap->device);
    SDL_PauseAudioDevice(ap->device);
    // ap->device is owned by ap->stream
    SDL_DestroyAudioStream(ap->stream);
    ap->stream = NULL;
    ap->device = 0;
}

void
sc_audio_player_handle_idle(struct sc_audio_player *ap) {
    sc_mutex_lock(&ap->stream_mutex);
    if (ap->closed || !ap->stream || ap->keep_open) {
        sc_mutex_unlock(&ap->stream_mutex);
        return;
    }

    uint32_t empty = atomic_load_explicit(&ap->empty_samples,
                                          memory_order_acquire);
    if (empty >= ap->idle_threshold_samples
            && sc_audiobuf_can_read(&ap->audioreg.buf) == 0) {
        LOGD("[Audio] Closing idle playback stream after prolonged silence");
        sc_audio_player_close_stream_locked(ap);
        ap->needs_regulator_reset = true;
    }
    atomic_store_explicit(&ap->idle_event_posted, false, memory_order_release);
    sc_mutex_unlock(&ap->stream_mutex);
}

static enum sc_sink_result
sc_audio_player_frame_sink_push(struct sc_frame_sink *sink,
                                const AVFrame *frame) {
    struct sc_audio_player *ap = DOWNCAST(sink);

    sc_mutex_lock(&ap->stream_mutex);
    if (!ap->stream) {
        if (!ap->keep_open && sc_audio_player_is_frame_silent(frame)) {
            sc_mutex_unlock(&ap->stream_mutex);
            return SC_SINK_OK;
        }
        if (ap->needs_regulator_reset) {
            sc_audio_regulator_reset(&ap->audioreg);
            ap->needs_regulator_reset = false;
        }
        bool ok = sc_audio_regulator_push(&ap->audioreg, frame);
        if (!ok) {
            sc_mutex_unlock(&ap->stream_mutex);
            return SC_SINK_KO;
        }
        if (!sc_audio_player_open_stream_locked(ap)) {
            sc_mutex_unlock(&ap->stream_mutex);
            return SC_SINK_KO;
        }
        sc_mutex_unlock(&ap->stream_mutex);
        return SC_SINK_OK;
    }

    atomic_store_explicit(&ap->empty_samples, 0, memory_order_relaxed);
    bool ok = sc_audio_regulator_push(&ap->audioreg, frame);
    sc_mutex_unlock(&ap->stream_mutex);
    return ok ? SC_SINK_OK : SC_SINK_KO;
}

static bool
sc_audio_player_frame_sink_open(struct sc_frame_sink *sink,
                                const AVCodecContext *ctx,
                                const struct sc_stream_session *session) {
    (void) session;

    struct sc_audio_player *ap = DOWNCAST(sink);

    assert(ctx->ch_layout.nb_channels > 0 && ctx->ch_layout.nb_channels < 256);
    uint8_t nb_channels = ctx->ch_layout.nb_channels;

    assert(ctx->sample_rate > 0);
    assert(!av_sample_fmt_is_planar(SC_AV_SAMPLE_FMT));
    int out_bytes_per_sample = av_get_bytes_per_sample(SC_AV_SAMPLE_FMT);
    assert(out_bytes_per_sample > 0);

    uint32_t target_buffering_samples =
        ap->target_buffering_delay * ctx->sample_rate / SC_TICK_FREQ;

    size_t sample_size = nb_channels * out_bytes_per_sample;
    bool ok = sc_audio_regulator_init(&ap->audioreg, sample_size, ctx,
                                      target_buffering_samples);
    if (!ok) {
        return false;
    }

    uint64_t aout_samples = ap->output_buffer_duration * ctx->sample_rate
                                                       / SC_TICK_FREQ;
    assert(aout_samples <= 0xFFFF);

    char str[5 + 1]; // max 65535
    int r = snprintf(str, sizeof(str), "%" PRIu16, (uint16_t) aout_samples);
    assert(r >= 0 && (size_t) r < sizeof(str));
    (void) r;
    if (!SDL_SetHint(SDL_HINT_AUDIO_DEVICE_SAMPLE_FRAMES, str)) {
        LOGE("Could not set audio output buffer");
        sc_audio_regulator_destroy(&ap->audioreg);
        return false;
    }

    // Make the buffer at least 1024 samples long (the hint is not always
    // honored)
    uint64_t aout_buffer_samples = MAX(1024, aout_samples);
    ap->aout_buffer_size = aout_buffer_samples * sample_size;
    ap->aout_buffer = sc_allocarray(aout_buffer_samples, sample_size);
    if (!ap->aout_buffer) {
        sc_audio_regulator_destroy(&ap->audioreg);
        return false;
    }

    ap->spec.freq = ctx->sample_rate;
    ap->spec.format = SC_SDL_SAMPLE_FMT;
    ap->spec.channels = nb_channels;
    ap->idle_threshold_samples = (uint32_t) ctx->sample_rate * 3 / 2; // 1.5s

    sc_mutex_lock(&ap->stream_mutex);
    ap->closed = false;
    ap->needs_regulator_reset = false;
    if (ap->keep_open) {
        if (!sc_audio_player_open_stream_locked(ap)) {
            ap->closed = true;
            sc_mutex_unlock(&ap->stream_mutex);
            free(ap->aout_buffer);
            sc_audio_regulator_destroy(&ap->audioreg);
            return false;
        }
    }
    sc_mutex_unlock(&ap->stream_mutex);

    return true;
}

static void
sc_audio_player_frame_sink_close(struct sc_frame_sink *sink) {
    struct sc_audio_player *ap = DOWNCAST(sink);

    sc_mutex_lock(&ap->stream_mutex);
    ap->closed = true;
    sc_audio_player_close_stream_locked(ap);
    sc_mutex_unlock(&ap->stream_mutex);

    sc_audio_regulator_destroy(&ap->audioreg);

    free(ap->aout_buffer);
}

bool
sc_audio_player_init(struct sc_audio_player *ap, sc_tick target_buffering,
                     sc_tick output_buffer_duration) {
    if (!sc_mutex_init(&ap->stream_mutex)) {
        return false;
    }

    ap->target_buffering_delay = target_buffering;
    ap->output_buffer_duration = output_buffer_duration;
    ap->stream = NULL;
    ap->device = 0;
    const char *keep_open_env = getenv("SCRCPY_AUDIO_KEEP_OPEN");
    ap->keep_open = keep_open_env && keep_open_env[0] == '1';
    ap->closed = true;
    ap->needs_regulator_reset = false;
    ap->idle_threshold_samples = 0;
    atomic_init(&ap->empty_samples, 0);
    atomic_init(&ap->idle_event_posted, false);

    static const struct sc_frame_sink_ops ops = {
        .open = sc_audio_player_frame_sink_open,
        .close = sc_audio_player_frame_sink_close,
        .push = sc_audio_player_frame_sink_push,
    };

    ap->frame_sink.ops = &ops;
    return true;
}

void
sc_audio_player_destroy(struct sc_audio_player *ap) {
    sc_mutex_destroy(&ap->stream_mutex);
}
