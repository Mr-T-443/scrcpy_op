package com.genymobile.scrcpy.audio;

import com.genymobile.scrcpy.AndroidVersions;
import com.genymobile.scrcpy.AsyncProcessor;
import com.genymobile.scrcpy.Options;
import com.genymobile.scrcpy.device.Streamer;
import com.genymobile.scrcpy.model.Codec;
import com.genymobile.scrcpy.model.CodecOption;
import com.genymobile.scrcpy.model.ConfigurationException;
import com.genymobile.scrcpy.util.CodecUtils;
import com.genymobile.scrcpy.util.IO;
import com.genymobile.scrcpy.util.Ln;
import com.genymobile.scrcpy.util.LogUtils;

import android.annotation.TargetApi;
import android.media.MediaCodec;
import android.media.MediaFormat;
import android.os.Build;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.Looper;
import android.os.Process;

import java.io.IOException;
import java.nio.ByteBuffer;
import java.util.List;

public final class AudioEncoder implements AsyncProcessor {

    private static final int QUEUE_CAPACITY = 64;

    // Encode initial warmup blocks unconditionally so MediaCodec emits its
    // codec config packet and initial frames (required by desktop recorder).
    private static final int INITIAL_PASS_BLOCKS = 6; // ~128 ms
    // Keep encoding trailing silence briefly to flush encoder overlap/tail cleanly.
    private static final int SILENCE_HANGOVER_BLOCKS = 12; // ~256 ms

    private static final int SAMPLE_RATE = AudioConfig.SAMPLE_RATE;
    private static final int CHANNELS = AudioConfig.CHANNELS;

    private final AudioCapture capture;
    private final Streamer streamer;
    private final int bitRate;
    private final List<CodecOption> codecOptions;
    private final String encoderName;

    private boolean recreatePts;
    private long previousPts;

    // Pre-allocated ring queues avoid per-frame object allocation in MediaCodec callbacks
    private final Object inputLock = new Object();
    private final int[] inputIndices = new int[QUEUE_CAPACITY];
    private int inputHead;
    private int inputTail;
    private int inputCount;

    private final Object outputLock = new Object();
    private final int[] outputIndices = new int[QUEUE_CAPACITY];
    private final MediaCodec.BufferInfo[] outputInfos = new MediaCodec.BufferInfo[QUEUE_CAPACITY];
    private int outputHead;
    private int outputTail;
    private int outputCount;

    private Thread thread;
    private HandlerThread mediaCodecThread;

    private Thread inputThread;
    private Thread outputThread;

    private boolean ended;

    public AudioEncoder(AudioCapture capture, Streamer streamer, Options options) {
        this.capture = capture;
        this.streamer = streamer;
        this.bitRate = options.getAudioBitRate();
        this.codecOptions = options.getAudioCodecOptions();
        this.encoderName = options.getAudioEncoder();
        for (int i = 0; i < QUEUE_CAPACITY; ++i) {
            outputInfos[i] = new MediaCodec.BufferInfo();
        }
    }

    private static MediaFormat createFormat(String mimeType, int bitRate, List<CodecOption> codecOptions) {
        MediaFormat format = new MediaFormat();
        format.setString(MediaFormat.KEY_MIME, mimeType);
        format.setInteger(MediaFormat.KEY_BIT_RATE, bitRate);
        format.setInteger(MediaFormat.KEY_CHANNEL_COUNT, CHANNELS);
        format.setInteger(MediaFormat.KEY_SAMPLE_RATE, SAMPLE_RATE);

        if (codecOptions != null) {
            for (CodecOption option : codecOptions) {
                String key = option.getKey();
                Object value = option.getValue();
                CodecUtils.setCodecOption(format, key, value);
                Ln.d("Audio codec option set: " + key + " (" + value.getClass().getSimpleName() + ") = " + value);
            }
        }

        return format;
    }

    private static boolean isBufferSilent(ByteBuffer buf, int offset, int size) {
        int end = offset + size;
        int pos = offset;
        int alignedEnd = end - 7;
        while (pos < alignedEnd) {
            if (buf.getLong(pos) != 0L) {
                return false;
            }
            pos += 8;
        }
        while (pos < end) {
            if (buf.get(pos) != 0) {
                return false;
            }
            ++pos;
        }
        return true;
    }

    @TargetApi(AndroidVersions.API_24_ANDROID_7_0)
    private void inputThread(MediaCodec mediaCodec, AudioCapture capture) throws IOException, InterruptedException {
        try {
            Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_AUDIO);
        } catch (IllegalArgumentException | SecurityException ignored) {
            // ignore if disallowed
        }
        final MediaCodec.BufferInfo bufferInfo = new MediaCodec.BufferInfo();

        int heldIndex = -1;
        ByteBuffer heldBuffer = null;
        int blocksSent = 0;
        int consecutiveSilentBlocks = 0;

        while (!Thread.currentThread().isInterrupted()) {
            if (heldIndex < 0) {
                synchronized (inputLock) {
                    while (inputCount == 0) {
                        inputLock.wait();
                    }
                    heldIndex = inputIndices[inputHead];
                    inputHead = (inputHead + 1) % QUEUE_CAPACITY;
                    --inputCount;
                    inputLock.notify();
                }
                heldBuffer = mediaCodec.getInputBuffer(heldIndex);
            }

            heldBuffer.clear();
            int r = capture.read(heldBuffer, bufferInfo);
            if (r <= 0) {
                throw new IOException("Could not read audio: " + r);
            }

            if (isBufferSilent(heldBuffer, bufferInfo.offset, bufferInfo.size)) {
                ++consecutiveSilentBlocks;
                if (blocksSent >= INITIAL_PASS_BLOCKS && consecutiveSilentBlocks > SILENCE_HANGOVER_BLOCKS) {
                    // Exact digital silence past hangover: reuse the held input
                    // buffer on the next read without waking MediaCodec/C2.
                    continue;
                }
            } else {
                consecutiveSilentBlocks = 0;
            }

            mediaCodec.queueInputBuffer(heldIndex, bufferInfo.offset, bufferInfo.size, bufferInfo.presentationTimeUs, bufferInfo.flags);
            heldIndex = -1;
            heldBuffer = null;
            if (blocksSent < INITIAL_PASS_BLOCKS) {
                ++blocksSent;
            }
        }
    }

    private void outputThread(MediaCodec mediaCodec) throws IOException, InterruptedException {
        try {
            Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_AUDIO);
        } catch (IllegalArgumentException | SecurityException ignored) {
            // ignore if disallowed
        }
        streamer.writeAudioHeader();
        final MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();

        while (!Thread.currentThread().isInterrupted()) {
            int index;
            synchronized (outputLock) {
                while (outputCount == 0) {
                    outputLock.wait();
                }
                index = outputIndices[outputHead];
                MediaCodec.BufferInfo queuedInfo = outputInfos[outputHead];
                info.set(queuedInfo.offset, queuedInfo.size, queuedInfo.presentationTimeUs, queuedInfo.flags);
                outputHead = (outputHead + 1) % QUEUE_CAPACITY;
                --outputCount;
                outputLock.notify();
            }
            ByteBuffer buffer = mediaCodec.getOutputBuffer(index);
            try {
                if (recreatePts) {
                    fixTimestamp(info);
                }
                streamer.writePacket(buffer, info);
            } finally {
                mediaCodec.releaseOutputBuffer(index, false);
            }
        }
    }

    private void fixTimestamp(MediaCodec.BufferInfo bufferInfo) {
        assert recreatePts;

        if ((bufferInfo.flags & MediaCodec.BUFFER_FLAG_CODEC_CONFIG) != 0) {
            // Config packet, nothing to fix
            return;
        }

        long pts = bufferInfo.presentationTimeUs;
        if (previousPts != 0) {
            long now = System.nanoTime() / 1000;
            // This specific encoder produces PTS matching the exact number of samples
            long duration = pts - previousPts;
            bufferInfo.presentationTimeUs = now - duration;
        }

        previousPts = pts;
    }

    @Override
    public void start(TerminationListener listener) {
        thread = new Thread(() -> {
            boolean fatalError = false;
            try {
                encode();
            } catch (ConfigurationException e) {
                // Do not print stack trace, a user-friendly error-message has already been logged
                fatalError = true;
            } catch (AudioCaptureException e) {
                // Do not print stack trace, a user-friendly error-message has already been logged
            } catch (IOException e) {
                Ln.e("Audio encoding error", e);
                fatalError = true;
            } finally {
                Ln.d("Audio encoder stopped");
                listener.onTerminated(fatalError);
            }
        }, "audio-encoder");
        thread.start();
    }

    @Override
    public void stop() {
        if (thread != null) {
            // Just wake up the blocking wait from the thread, so that it properly releases all its resources and terminates
            end();
        }
    }

    @Override
    public void join() throws InterruptedException {
        if (thread != null) {
            thread.join();
        }
    }

    private synchronized void end() {
        ended = true;
        notify();
    }

    private synchronized void waitEnded() {
        try {
            while (!ended) {
                wait();
            }
        } catch (InterruptedException e) {
            // ignore
        }
    }

    @TargetApi(AndroidVersions.API_23_ANDROID_6_0)
    private void encode() throws IOException, ConfigurationException, AudioCaptureException {
        if (Build.VERSION.SDK_INT < AndroidVersions.API_30_ANDROID_11) {
            Ln.w("Audio disabled: it is not supported before Android 11");
            streamer.writeDisableStream(false);
            return;
        }

        MediaCodec mediaCodec = null;

        boolean mediaCodecStarted = false;
        try {
            capture.checkCompatibility(); // throws an AudioCaptureException on error

            Codec codec = streamer.getCodec();
            mediaCodec = createMediaCodec(codec, encoderName);

            // The default OPUS and FLAC encoders overwrite the input PTS with a value that matches the number of samples. This is not the behavior
            // we want: it ignores any audio clock drift and hard silences (packets not produced on silence). To work around this behavior,
            // regenerate PTS based on the current time and the packet duration.
            String codecName = mediaCodec.getCanonicalName();
            recreatePts = "c2.android.opus.encoder".equals(codecName) || "c2.android.flac.encoder".equals(codecName);

            mediaCodecThread = new HandlerThread("media-codec");
            mediaCodecThread.start();

            MediaFormat format = createFormat(codec.getMimeType(), bitRate, codecOptions);
            mediaCodec.setCallback(new EncoderCallback(), new Handler(mediaCodecThread.getLooper()));
            mediaCodec.configure(format, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);

            capture.start();

            final MediaCodec mediaCodecRef = mediaCodec;
            inputThread = new Thread(() -> {
                try {
                    inputThread(mediaCodecRef, capture);
                } catch (IOException | InterruptedException e) {
                    Ln.e("Audio capture error", e);
                } finally {
                    end();
                }
            }, "audio-in");

            outputThread = new Thread(() -> {
                try {
                    outputThread(mediaCodecRef);
                } catch (InterruptedException e) {
                    // this is expected on close
                } catch (IOException e) {
                    // Broken pipe is expected on close, because the socket is closed by the client
                    if (!IO.isBrokenPipe(e)) {
                        Ln.e("Audio encoding error", e);
                    }
                } finally {
                    end();
                }
            }, "audio-out");

            mediaCodec.start();
            mediaCodecStarted = true;
            inputThread.start();
            outputThread.start();

            waitEnded();
        } catch (AudioCaptureException e) {
            // Notify the client that the audio could not be captured
            streamer.writeDisableStream(false);
            throw e;
        } catch (Throwable e) {
            // Notify the error to make scrcpy exit
            streamer.writeDisableStream(true);
            throw e;
        } finally {
            // Cleanup everything (either at the end or on error at any step of the initialization)
            if (mediaCodecThread != null) {
                Looper looper = mediaCodecThread.getLooper();
                if (looper != null) {
                    looper.quitSafely();
                }
            }
            if (inputThread != null) {
                inputThread.interrupt();
            }
            if (outputThread != null) {
                outputThread.interrupt();
            }

            try {
                if (mediaCodecThread != null) {
                    mediaCodecThread.join();
                }
                if (inputThread != null) {
                    inputThread.join();
                }
                if (outputThread != null) {
                    outputThread.join();
                }
            } catch (InterruptedException e) {
                // Should never happen
                throw new AssertionError(e);
            }

            if (mediaCodec != null) {
                if (mediaCodecStarted) {
                    mediaCodec.stop();
                }
                mediaCodec.release();
            }
            if (capture != null) {
                capture.stop();
            }
        }
    }

    private static MediaCodec createMediaCodec(Codec codec, String encoderName) throws IOException, ConfigurationException {
        if (encoderName != null) {
            Ln.d("Creating audio encoder by name: '" + encoderName + "'");
            try {
                MediaCodec mediaCodec = MediaCodec.createByCodecName(encoderName);
                String mimeType = Codec.getMimeType(mediaCodec);
                if (!codec.getMimeType().equals(mimeType)) {
                    Ln.e("Audio encoder type for \"" + encoderName + "\" (" + mimeType + ") does not match codec type (" + codec.getMimeType() + ")");
                    throw new ConfigurationException("Incorrect encoder type: " + encoderName);
                }
                return mediaCodec;
            } catch (IllegalArgumentException e) {
                Ln.e("Audio encoder '" + encoderName + "' for " + codec.getName() + " not found\n" + LogUtils.buildAudioEncoderListMessage());
                throw new ConfigurationException("Unknown encoder: " + encoderName);
            } catch (IOException e) {
                Ln.e("Could not create audio encoder '" + encoderName + "' for " + codec.getName() + "\n" + LogUtils.buildAudioEncoderListMessage());
                throw e;
            }
        }

        try {
            MediaCodec mediaCodec = MediaCodec.createEncoderByType(codec.getMimeType());
            Ln.d("Using audio encoder: '" + mediaCodec.getName() + "'");
            return mediaCodec;
        } catch (IOException | IllegalArgumentException e) {
            Ln.e("Could not create default audio encoder for " + codec.getName() + "\n" + LogUtils.buildAudioEncoderListMessage());
            throw e;
        }
    }

    private final class EncoderCallback extends MediaCodec.Callback {
        @TargetApi(AndroidVersions.API_24_ANDROID_7_0)
        @Override
        public void onInputBufferAvailable(MediaCodec codec, int index) {
            try {
                synchronized (inputLock) {
                    while (inputCount == QUEUE_CAPACITY) {
                        inputLock.wait();
                    }
                    inputIndices[inputTail] = index;
                    inputTail = (inputTail + 1) % QUEUE_CAPACITY;
                    ++inputCount;
                    inputLock.notify();
                }
            } catch (InterruptedException e) {
                end();
            }
        }

        @Override
        public void onOutputBufferAvailable(MediaCodec codec, int index, MediaCodec.BufferInfo bufferInfo) {
            try {
                synchronized (outputLock) {
                    while (outputCount == QUEUE_CAPACITY) {
                        outputLock.wait();
                    }
                    outputIndices[outputTail] = index;
                    outputInfos[outputTail].set(bufferInfo.offset, bufferInfo.size, bufferInfo.presentationTimeUs, bufferInfo.flags);
                    outputTail = (outputTail + 1) % QUEUE_CAPACITY;
                    ++outputCount;
                    outputLock.notify();
                }
            } catch (InterruptedException e) {
                end();
            }
        }

        @Override
        public void onError(MediaCodec codec, MediaCodec.CodecException e) {
            Ln.e("MediaCodec error", e);
            end();
        }

        @Override
        public void onOutputFormatChanged(MediaCodec codec, MediaFormat format) {
            // ignore
        }
    }
}
