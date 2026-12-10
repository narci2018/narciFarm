package io.narcifarm.agent

import android.Manifest
import android.annotation.SuppressLint
import android.content.Context
import android.content.pm.PackageManager
import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioPlaybackCaptureConfiguration
import android.media.AudioRecord
import android.media.projection.MediaProjection
import android.os.Build
import androidx.core.content.ContextCompat
import java.nio.ByteBuffer
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Android 10 (API 29+) internal playback audio capture using the active MediaProjection.
 * Streams 24 kHz mono PCM16 frames over WebSocket with frame header [0x02][sr u32 BE][ch u8][PCM16 LE].
 */
class AudioStreamer(
    private val context: Context,
    private val projection: MediaProjection,
    private val onPacket: (ByteArray) -> Unit,
    private val onLog: (String) -> Unit,
    private val getQueueBytes: () -> Long = { 0L }
) {
    companion object {
        private const val SAMPLE_RATE = 24000
        private const val CHANNELS = 1
        private const val FRAME_SAMPLES = 960 // 40 ms @ 24 kHz -> 1920 bytes PCM16
        private const val QUEUE_SKIP_AUDIO_BYTES = 256L * 1024L
    }

    private val lock = Any()
    private val running = AtomicBoolean(false)
    private var recorder: AudioRecord? = null
    private var worker: Thread? = null

    @SuppressLint("MissingPermission")
    fun start() {
        synchronized(lock) {
            if (running.get()) return
            if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) {
                onLog("[audio] 当前系统低于 Android 10，跳过声音同步（仅视频推流）")
                return
            }
            if (ContextCompat.checkSelfPermission(context, Manifest.permission.RECORD_AUDIO)
                != PackageManager.PERMISSION_GRANTED
            ) {
                onLog("[audio] 未授予声音同步权限，仅视频推流")
                return
            }

            try {
                val cfg = AudioPlaybackCaptureConfiguration.Builder(projection)
                    .addMatchingUsage(AudioAttributes.USAGE_MEDIA)
                    .addMatchingUsage(AudioAttributes.USAGE_GAME)
                    .addMatchingUsage(AudioAttributes.USAGE_UNKNOWN)
                    .build()

                val audioFormat = AudioFormat.Builder()
                    .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                    .setSampleRate(SAMPLE_RATE)
                    .setChannelMask(AudioFormat.CHANNEL_IN_MONO)
                    .build()

                val minBuf = AudioRecord.getMinBufferSize(
                    SAMPLE_RATE,
                    AudioFormat.CHANNEL_IN_MONO,
                    AudioFormat.ENCODING_PCM_16BIT
                ).coerceAtLeast(FRAME_SAMPLES * 4)

                val rec = AudioRecord.Builder()
                    .setAudioFormat(audioFormat)
                    .setBufferSizeInBytes(minBuf * 2)
                    .setAudioPlaybackCaptureConfig(cfg)
                    .build()

                if (rec.state != AudioRecord.STATE_INITIALIZED) {
                    rec.release()
                    onLog("[audio] 音频采集初始化失败，保持纯视频推流")
                    return
                }

                rec.startRecording()
                recorder = rec
                running.set(true)
                worker = Thread({ captureLoop(rec) }, "narci-audio").apply { start() }
                onLog("[audio] 手机声音同步已启动 (${SAMPLE_RATE}Hz PCM)")
            } catch (e: Throwable) {
                running.set(false)
                onLog("[audio] 声音采集启动跳过: ${e.message ?: e.javaClass.simpleName}")
            }
        }
    }

    private fun captureLoop(rec: AudioRecord) {
        val pcmBytes = ByteArray(FRAME_SAMPLES * 2)
        while (running.get()) {
            try {
                val n = rec.read(pcmBytes, 0, pcmBytes.size, AudioRecord.READ_BLOCKING)
                if (n <= 0) continue
                if (getQueueBytes() > QUEUE_SKIP_AUDIO_BYTES) continue
                val pkt = ByteBuffer.allocate(6 + n).apply {
                    put(0x02.toByte())
                    putInt(SAMPLE_RATE)
                    put(CHANNELS.toByte())
                    put(pcmBytes, 0, n)
                }.array()
                onPacket(pkt)
            } catch (_: Throwable) {
                if (!running.get()) break
            }
        }
    }

    fun stop() {
        synchronized(lock) {
            running.set(false)
            try { recorder?.stop() } catch (_: Throwable) {}
            try { worker?.join(300) } catch (_: Throwable) {}
            worker = null
            try { recorder?.release() } catch (_: Throwable) {}
            recorder = null
        }
    }
}
