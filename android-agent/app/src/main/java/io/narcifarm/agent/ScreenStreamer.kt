package io.narcifarm.agent

import android.graphics.Bitmap
import android.graphics.PixelFormat
import android.hardware.display.DisplayManager
import android.hardware.display.VirtualDisplay
import android.media.ImageReader
import android.media.MediaCodec
import android.media.MediaCodecInfo
import android.media.MediaFormat
import android.media.projection.MediaProjection
import android.os.Build
import android.os.Bundle
import android.view.Surface
import java.io.ByteArrayOutputStream
import java.nio.ByteBuffer
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Android 14 (API 34+) prohibits creating multiple VirtualDisplays on the same MediaProjection.
 * Uses a single persistent VirtualDisplay + low-latency CBR H.264 encoder + WebSocket queue
 * backpressure dropping (GOP-aware with on-demand IDR recovery).
 */
class ScreenStreamer(
    private val projection: MediaProjection,
    private val onPacket: (ByteArray) -> Unit,
    private val onLog: (String) -> Unit,
    private val getQueueBytes: () -> Long = { 0L }
) {
    companion object {
        private const val QUEUE_DROP_DELTA_BYTES = 256L * 1024L
        private const val QUEUE_DROP_KEY_BYTES = 512L * 1024L
    }

    private val lock = Any()
    private var codec: MediaCodec? = null
    private var virtualDisplay: VirtualDisplay? = null
    private var surface: Surface? = null
    private var worker: Thread? = null
    private val running = AtomicBoolean(false)

    var streamWidth: Int = 0
        private set
    var streamHeight: Int = 0
        private set

    private fun ensureVirtualDisplay(w: Int, h: Int, dpi: Int, targetSurface: Surface) {
        val safeDpi = dpi.coerceAtLeast(160)
        val existing = virtualDisplay
        if (existing == null) {
            virtualDisplay = projection.createVirtualDisplay(
                "narci-mirror",
                w,
                h,
                safeDpi,
                DisplayManager.VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR,
                targetSurface,
                null,
                null
            )
        } else {
            existing.resize(w, h, safeDpi)
            existing.surface = targetSurface
        }
    }

    private fun createAndConfigureEncoder(w: Int, h: Int, bitrate: Int, fps: Int): MediaCodec {
        val hq = MediaFormat.createVideoFormat(MediaFormat.MIMETYPE_VIDEO_AVC, w, h).apply {
            setInteger(MediaFormat.KEY_COLOR_FORMAT, MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface)
            setInteger(MediaFormat.KEY_BIT_RATE, bitrate)
            setInteger(MediaFormat.KEY_FRAME_RATE, fps)
            setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 1)
            setLong(MediaFormat.KEY_REPEAT_PREVIOUS_FRAME_AFTER, 100_000L)
            setInteger(MediaFormat.KEY_BITRATE_MODE, MediaCodecInfo.EncoderCapabilities.BITRATE_MODE_CBR)
            setInteger(MediaFormat.KEY_PROFILE, MediaCodecInfo.CodecProfileLevel.AVCProfileHigh)
            setInteger(MediaFormat.KEY_LEVEL, MediaCodecInfo.CodecProfileLevel.AVCLevel41)
            setInteger(MediaFormat.KEY_PRIORITY, 0)
            setInteger(MediaFormat.KEY_OPERATING_RATE, fps)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                setInteger(MediaFormat.KEY_MAX_B_FRAMES, 0)
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                setInteger(MediaFormat.KEY_LATENCY, 1)
            }
        }
        val mc = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_VIDEO_AVC)
        try {
            mc.configure(hq, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE)
            return mc
        } catch (_: Throwable) {
            try { mc.release() } catch (_: Throwable) {}
        }

        val fallback = MediaFormat.createVideoFormat(MediaFormat.MIMETYPE_VIDEO_AVC, w, h).apply {
            setInteger(MediaFormat.KEY_COLOR_FORMAT, MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface)
            setInteger(MediaFormat.KEY_BIT_RATE, bitrate)
            setInteger(MediaFormat.KEY_FRAME_RATE, fps)
            setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 1)
            setLong(MediaFormat.KEY_REPEAT_PREVIOUS_FRAME_AFTER, 100_000L)
        }
        val fbMc = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_VIDEO_AVC)
        fbMc.configure(fallback, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE)
        return fbMc
    }

    fun start(rawWidth: Int, rawHeight: Int, dpi: Int, maxSize: Int, bitrate: Int, fps: Int): Pair<Int, Int> {
        synchronized(lock) {
            stopStreamLocked()

            val scale = if (maxOf(rawWidth, rawHeight) > maxSize) {
                maxSize.toFloat() / maxOf(rawWidth, rawHeight).toFloat()
            } else 1.0f

            val w = align16((rawWidth * scale).toInt().coerceAtLeast(320))
            val h = align16((rawHeight * scale).toInt().coerceAtLeast(320))
            streamWidth = w
            streamHeight = h

            val mc = createAndConfigureEncoder(w, h, bitrate, fps)
            val inputSurface = mc.createInputSurface()
            mc.start()

            ensureVirtualDisplay(w, h, dpi, inputSurface)

            codec = mc
            surface = inputSurface
            running.set(true)

            worker = Thread({ drainLoop(mc) }, "narci-h264").apply { start() }
            onLog("[stream] H.264 编码推流已启动 ${w}x${h} @${fps}fps ${bitrate / 1_000_000}Mbps")
            return Pair(w, h)
        }
    }

    private fun requestSyncFrameQuietly(mc: MediaCodec) {
        try {
            val b = Bundle().apply { putInt(MediaCodec.PARAMETER_KEY_REQUEST_SYNC_FRAME, 0) }
            mc.setParameters(b)
        } catch (_: Throwable) {}
    }

    private fun drainLoop(mc: MediaCodec) {
        val info = MediaCodec.BufferInfo()
        var waitingForKeyFrame = false
        var lastSyncReqMs = 0L

        while (running.get()) {
            try {
                val idx = mc.dequeueOutputBuffer(info, 25_000L)
                if (idx >= 0) {
                    val buf = mc.getOutputBuffer(idx)
                    if (buf != null && info.size > 0) {
                        buf.position(info.offset)
                        buf.limit(info.offset + info.size)

                        val isConfig = (info.flags and MediaCodec.BUFFER_FLAG_CODEC_CONFIG) != 0
                        val isKey = (info.flags and MediaCodec.BUFFER_FLAG_KEY_FRAME) != 0

                        if (isConfig) {
                            val payload = ByteArray(info.size)
                            buf.get(payload)
                            val pkt = ByteArray(1 + payload.size)
                            pkt[0] = 0x03
                            System.arraycopy(payload, 0, pkt, 1, payload.size)
                            onPacket(pkt)
                        } else {
                            val qBytes = getQueueBytes()
                            val now = System.currentTimeMillis()
                            if (isKey) {
                                if (qBytes > QUEUE_DROP_KEY_BYTES) {
                                    waitingForKeyFrame = true
                                    if (now - lastSyncReqMs > 500L) {
                                        lastSyncReqMs = now
                                        requestSyncFrameQuietly(mc)
                                    }
                                } else {
                                    waitingForKeyFrame = false
                                    val payload = ByteArray(info.size)
                                    buf.get(payload)
                                    val pkt = ByteBuffer.allocate(10 + payload.size).apply {
                                        put(0x01.toByte())
                                        put(1.toByte())
                                        putLong(info.presentationTimeUs)
                                        put(payload)
                                    }.array()
                                    onPacket(pkt)
                                }
                            } else {
                                if (waitingForKeyFrame) {
                                    // 等待下一个关键帧以防破坏 GOP 参考链
                                } else if (qBytes > QUEUE_DROP_DELTA_BYTES) {
                                    waitingForKeyFrame = true
                                    if (now - lastSyncReqMs > 500L) {
                                        lastSyncReqMs = now
                                        requestSyncFrameQuietly(mc)
                                    }
                                } else {
                                    val payload = ByteArray(info.size)
                                    buf.get(payload)
                                    val pkt = ByteBuffer.allocate(10 + payload.size).apply {
                                        put(0x01.toByte())
                                        put(0.toByte())
                                        putLong(info.presentationTimeUs)
                                        put(payload)
                                    }.array()
                                    onPacket(pkt)
                                }
                            }
                        }
                    }
                    mc.releaseOutputBuffer(idx, false)
                }
            } catch (_: Throwable) {
                if (!running.get()) break
            }
        }
    }

    fun capturePngOnce(rawWidth: Int, rawHeight: Int, dpi: Int): ByteArray? {
        synchronized(lock) {
            if (running.get()) return null
            val scale = 960f / maxOf(rawWidth, rawHeight).toFloat()
            val w = if (scale < 1f) (rawWidth * scale).toInt().coerceAtLeast(320) else rawWidth.coerceAtLeast(320)
            val h = if (scale < 1f) (rawHeight * scale).toInt().coerceAtLeast(320) else rawHeight.coerceAtLeast(320)
            val reader = ImageReader.newInstance(w, h, PixelFormat.RGBA_8888, 2)
            return try {
                ensureVirtualDisplay(w, h, dpi, reader.surface)
                var png: ByteArray? = null
                for (attempt in 0..8) {
                    Thread.sleep(60)
                    val img = reader.acquireLatestImage() ?: continue
                    val plane = img.planes[0]
                    val rowStride = plane.rowStride
                    val pixelStride = plane.pixelStride
                    val rowPadding = rowStride - pixelStride * w
                    val bmp = Bitmap.createBitmap(w + rowPadding / pixelStride, h, Bitmap.Config.ARGB_8888)
                    bmp.copyPixelsFromBuffer(plane.buffer)
                    img.close()
                    val cropped = Bitmap.createBitmap(bmp, 0, 0, w, h)
                    bmp.recycle()
                    val baos = ByteArrayOutputStream()
                    cropped.compress(Bitmap.CompressFormat.PNG, 85, baos)
                    cropped.recycle()
                    png = baos.toByteArray()
                    break
                }
                png
            } finally {
                try { virtualDisplay?.surface = null } catch (_: Throwable) {}
                reader.close()
            }
        }
    }

    private fun stopStreamLocked() {
        running.set(false)
        try { virtualDisplay?.surface = null } catch (_: Throwable) {}
        try { worker?.join(500) } catch (_: Throwable) {}
        worker = null
        try { codec?.stop() } catch (_: Throwable) {}
        try { codec?.release() } catch (_: Throwable) {}
        codec = null
        try { surface?.release() } catch (_: Throwable) {}
        surface = null
    }

    fun stop() {
        synchronized(lock) {
            stopStreamLocked()
        }
    }

    fun releaseAll() {
        synchronized(lock) {
            stopStreamLocked()
            try { virtualDisplay?.release() } catch (_: Throwable) {}
            virtualDisplay = null
        }
    }

    private fun align16(v: Int): Int = ((v + 15) / 16) * 16
}
