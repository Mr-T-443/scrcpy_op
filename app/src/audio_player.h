#ifndef SC_AUDIO_PLAYER_H
#define SC_AUDIO_PLAYER_H

#include "common.h"

#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <SDL3/SDL_audio.h>

#include "audio_regulator.h"
#include "trait/frame_sink.h"
#include "util/thread.h"
#include "util/tick.h"

struct sc_audio_player {
    struct sc_frame_sink frame_sink;

    // The target buffering between the producer and the consumer. This value
    // is directly use for compensation.
    // Since audio capture and/or encoding on the device typically produce
    // blocks of 960 samples (20ms) or 1024 samples (~21.3ms), this target
    // value should be higher.
    sc_tick target_buffering_delay;

    // SDL audio output buffer size
    sc_tick output_buffer_duration;

    uint8_t *aout_buffer;
    size_t aout_buffer_size;

    // Protects stream lifecycle (lazy open, idle close, permanent close).
    // Never acquired from the SDL audio callback thread.
    sc_mutex stream_mutex;
    SDL_AudioSpec spec;
    SDL_AudioStream *stream;
    SDL_AudioDeviceID device; // owned by the audio stream
    bool keep_open;
    bool closed;
    bool needs_regulator_reset;

    // Idle auto-close tracking (updated by audio callback & decoder thread)
    uint32_t idle_threshold_samples;
    atomic_uint_least32_t empty_samples;
    atomic_bool idle_event_posted;

    struct sc_audio_regulator audioreg;
};

bool
sc_audio_player_init(struct sc_audio_player *ap, sc_tick target_buffering,
                     sc_tick audio_output_buffer);

void
sc_audio_player_destroy(struct sc_audio_player *ap);

// Called on the main thread on SC_EVENT_AUDIO_IDLE to release idle playback
// streams so the audio backend stops polling during prolonged silence.
void
sc_audio_player_handle_idle(struct sc_audio_player *ap);

#endif
