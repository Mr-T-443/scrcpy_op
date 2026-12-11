package com.genymobile.scrcpy.audio;

import android.media.MediaCodec;

import java.nio.ByteBuffer;

public interface AudioCapture {
    void checkCompatibility() throws AudioCaptureException;
    void start() throws AudioCaptureException;
    void stop();

    /**
     * Read a chunk of {@link AudioConfig#MAX_READ_SIZE} samples.
     *
     * @param outDirectBuffer The target buffer
     * @param outBufferInfo The info to provide to MediaCodec
     * @return the number of bytes actually read.
     */
    int read(ByteBuffer outDirectBuffer, MediaCodec.BufferInfo outBufferInfo);

    /**
     * Read a chunk of {@link AudioConfig#MAX_READ_SIZE} samples, optionally
     * skipping timestamp lookup and returning {@code outBufferInfo.size == 0}
     * when the chunk contains exact digital silence.
     */
    default int read(ByteBuffer outDirectBuffer, MediaCodec.BufferInfo outBufferInfo, boolean dropSilence) {
        return read(outDirectBuffer, outBufferInfo);
    }
}
