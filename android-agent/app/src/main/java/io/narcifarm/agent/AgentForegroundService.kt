package io.narcifarm.agent

import android.app.Activity
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.media.projection.MediaProjection
import android.media.projection.MediaProjectionManager
import android.os.BatteryManager
import android.os.Build
import android.os.IBinder
import android.util.Base64
import android.util.DisplayMetrics
import android.view.WindowManager
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

class AgentForegroundService : Service() {

    companion object {
        const val ACTION_START = "io.narcifarm.agent.START"
        const val ACTION_STOP = "io.narcifarm.agent.STOP"
        const val ACTION_SET_PROJECTION = "io.narcifarm.agent.SET_PROJECTION"
        const val ACTION_STATUS_BROADCAST = "io.narcifarm.agent.STATUS"
        const val EXTRA_URL = "url"
        const val EXTRA_TOKEN = "token"
        const val EXTRA_PROJ_CODE = "proj_code"
        const val EXTRA_PROJ_DATA = "proj_data"
        const val EXTRA_STATE = "state"
        const val EXTRA_LOG = "log"

        private const val CHANNEL_ID = "narcifarm_agent"
        private const val NOTIF_ID = 1001

        @Volatile
        var isConnected: Boolean = false
            private set

        @Volatile
        var currentState: String = "OFFLINE"
            private set

        @Volatile
        var projectionGranted: Boolean = false
            private set

        @Volatile
        var recentLog: String = "[agent] 等待连接..."
            private set
    }

    private var wsClient: AgentWsClient? = null
    private var mediaProjection: MediaProjection? = null
    private var streamer: ScreenStreamer? = null
    private var audioStreamer: AudioStreamer? = null
    private val hbExecutor = Executors.newSingleThreadScheduledExecutor()

    override fun onCreate() {
        super.onCreate()
        createChannel()
        wsClient = AgentWsClient(
            buildHello = { buildMetaPayload("hello") },
            onCommand = { id, action, params -> handleCommand(id, action, params) },
            onState = { connected, state ->
                isConnected = connected
                currentState = state
                updateNotification("narciFarm Agent · $state")
                broadcastUpdate(state = state, log = null)
            },
            onLog = { msg -> pushLog(msg) }
        )
        hbExecutor.scheduleAtFixedRate({
            if (isConnected) {
                try {
                    wsClient?.sendJson(buildMetaPayload("ping"))
                } catch (_: Throwable) {}
            }
        }, 15, 15, TimeUnit.SECONDS)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                audioStreamer?.stop()
                audioStreamer = null
                streamer?.releaseAll()
                streamer = null
                mediaProjection?.stop()
                mediaProjection = null
                projectionGranted = false
                wsClient?.disconnect()
                pushLog("[agent] 用户断开控制连接")
                stopForeground(STOP_FOREGROUND_REMOVE)
                stopSelf()
                return START_NOT_STICKY
            }
            ACTION_SET_PROJECTION -> {
                promoteForeground(withProjection = true, label = "narciFarm Agent · 投屏已授权")
                val code = intent.getIntExtra(EXTRA_PROJ_CODE, Activity.RESULT_CANCELED)
                val data = getParcelableIntentExtra(intent, EXTRA_PROJ_DATA)
                if (code == Activity.RESULT_OK && data != null) {
                    try {
                        audioStreamer?.stop()
                        audioStreamer = null
                        streamer?.releaseAll()
                        streamer = null
                        mediaProjection?.stop()
                        val mpm = getSystemService(Context.MEDIA_PROJECTION_SERVICE) as MediaProjectionManager
                        mediaProjection = mpm.getMediaProjection(code, data)
                        projectionGranted = mediaProjection != null
                        mediaProjection?.registerCallback(object : MediaProjection.Callback() {
                            override fun onStop() {
                                projectionGranted = false
                                audioStreamer?.stop()
                                audioStreamer = null
                                streamer?.releaseAll()
                                streamer = null
                                mediaProjection = null
                                pushLog("[stream] 系统录屏授权已停止")
                                broadcastUpdate(state = currentState, log = null)
                            }
                        }, null)
                        if (mediaProjection != null) {
                            streamer = ScreenStreamer(
                                projection = mediaProjection!!,
                                onPacket = { pkt -> wsClient?.sendBinary(pkt) },
                                onLog = { msg -> pushLog(msg) },
                                getQueueBytes = { wsClient?.queueSize() ?: 0L }
                            )
                            audioStreamer = AudioStreamer(
                                context = this,
                                projection = mediaProjection!!,
                                onPacket = { pkt -> wsClient?.sendBinary(pkt) },
                                onLog = { msg -> pushLog(msg) },
                                getQueueBytes = { wsClient?.queueSize() ?: 0L }
                            )
                            pushLog("[perm] 实时投屏权限已就绪")
                            if (isConnected) wsClient?.sendJson(buildMetaPayload("ping"))
                        }
                    } catch (e: Throwable) {
                        projectionGranted = false
                        pushLog("[perm] 获取录屏句柄失败: ${e.message}")
                    }
                }
                broadcastUpdate(state = currentState, log = null)
                return START_STICKY
            }
            else -> {
                promoteForeground(withProjection = projectionGranted, label = "narciFarm Agent · $currentState")
                val url = intent?.getStringExtra(EXTRA_URL) ?: AgentConfig.getServerUrl(this)
                val token = intent?.getStringExtra(EXTRA_TOKEN) ?: AgentConfig.getToken(this)
                if (url.isNotBlank() && token.isNotBlank()) {
                    AgentConfig.saveConnection(this, url, token)
                    wsClient?.connect(AgentConfig.buildWsUrl(url, token))
                } else {
                    pushLog("[agent] 请先填写中心服务地址和配对密钥")
                }
                return START_STICKY
            }
        }
    }

    @Suppress("DEPRECATION")
    private fun getParcelableIntentExtra(intent: Intent, key: String): Intent? {
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            intent.getParcelableExtra(key, Intent::class.java)
        } else {
            intent.getParcelableExtra(key)
        }
    }

    private fun promoteForeground(withProjection: Boolean, label: String) {
        val notif = buildNotification(label)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            val type = if (withProjection) {
                ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC or ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION
            } else {
                ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
            }
            startForeground(NOTIF_ID, notif, type)
        } else {
            startForeground(NOTIF_ID, notif)
        }
    }

    private fun handleCommand(id: String, action: String, params: JSONObject) {
        try {
            val data = JSONObject()
            val svc = NarciAccessibilityService.instance
            when (action) {
                "tap" -> {
                    val a11y = svc ?: throw IllegalStateException("手机未开启无障碍控制服务")
                    val err = a11y.performTap(params.getDouble("x").toFloat(), params.getDouble("y").toFloat())
                    if (err != null) throw IllegalStateException("手势点击失败: $err")
                }
                "swipe" -> {
                    val a11y = svc ?: throw IllegalStateException("手机未开启无障碍控制服务")
                    val err = a11y.performSwipe(
                        params.getDouble("x1").toFloat(),
                        params.getDouble("y1").toFloat(),
                        params.getDouble("x2").toFloat(),
                        params.getDouble("y2").toFloat(),
                        params.optLong("duration_ms", 300L)
                    )
                    if (err != null) throw IllegalStateException("手势滑动失败: $err")
                }
                "text" -> {
                    val a11y = svc ?: throw IllegalStateException("手机未开启无障碍控制服务")
                    val ok = a11y.performText(params.optString("text", ""))
                    if (!ok) throw IllegalStateException("未找到可输入文本框或粘贴失败")
                }
                "key" -> {
                    val a11y = svc ?: throw IllegalStateException("手机未开启无障碍控制服务")
                    val ok = a11y.performKey(params.optInt("keycode", 0))
                    if (!ok) throw IllegalStateException("无障碍按键不支持或执行失败")
                }
                "awake" -> {
                    val woken = svc?.wakeScreen() ?: false
                    data.put("woken", woken)
                }
                "battery" -> {
                    val (lvl, st) = readBattery()
                    data.put("level", lvl)
                    data.put("status", st)
                }
                "info" -> {
                    val (w, h, _) = readScreenMetrics()
                    data.put("width", w)
                    data.put("height", h)
                    data.put("model", Build.MODEL ?: "")
                    data.put("android_version", Build.VERSION.RELEASE ?: "")
                    data.put("sdk", Build.VERSION.SDK_INT)
                }
                "hierarchy" -> {
                    val a11y = svc ?: throw IllegalStateException("手机未开启无障碍控制服务")
                    data.put("xml", a11y.dumpHierarchyXml())
                }
                "screenshot" -> {
                    val (w, h, dpi) = readScreenMetrics()
                    val png = svc?.takeScreenshotPng()
                        ?: streamer?.capturePngOnce(w, h, dpi)
                        ?: throw IllegalStateException("截图需开启无障碍服务(Android 11+)或授予实时投屏权限")
                    data.put("png_b64", Base64.encodeToString(png, Base64.NO_WRAP))
                }
                "apps" -> {
                    val arr = JSONArray()
                    val pm = packageManager
                    @Suppress("DEPRECATION")
                    val pkgs = pm.getInstalledApplications(PackageManager.GET_META_DATA)
                    pkgs.filter { (it.flags and android.content.pm.ApplicationInfo.FLAG_SYSTEM) == 0 }
                        .map { it.packageName }
                        .sorted()
                        .forEach { arr.put(it) }
                    data.put("packages", arr)
                }
                "launch" -> {
                    val pkg = params.optString("package", "").trim()
                    val launch = packageManager.getLaunchIntentForPackage(pkg)
                        ?: throw IllegalStateException("未找到应用启动入口: $pkg")
                    launch.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                    startActivity(launch)
                }
                "start_stream" -> {
                    val s = streamer ?: throw IllegalStateException("手机尚未授予实时投屏权限，请在 App 中点击「去授权」")
                    val (rawW, rawH, dpi) = readScreenMetrics()
                    val (w, h) = s.start(
                        rawW,
                        rawH,
                        dpi,
                        params.optInt("max_size", 1280),
                        params.optInt("bitrate", 3_500_000),
                        params.optInt("fps", 30)
                    )
                    audioStreamer?.start()
                    data.put("width", w)
                    data.put("height", h)
                }
                "stop_stream" -> {
                    audioStreamer?.stop()
                    streamer?.stop()
                }
                else -> throw IllegalArgumentException("不支持的操作: $action")
            }
            sendResp(id, true, data, null)
        } catch (e: Throwable) {
            pushLog("[cmd] $action 失败: ${e.message}")
            sendResp(id, false, null, e.message ?: e.javaClass.simpleName)
        }
    }

    private fun sendResp(id: String, ok: Boolean, data: JSONObject?, error: String?) {
        val msg = JSONObject().apply {
            put("type", "resp")
            put("id", id)
            put("ok", ok)
            if (data != null) put("data", data)
            if (error != null) put("error", error)
        }
        wsClient?.sendJson(msg)
    }

    private fun buildMetaPayload(type: String): JSONObject {
        val (w, h, _) = readScreenMetrics()
        val (lvl, _) = readBattery()
        return JSONObject().apply {
            put("type", type)
            put("device_id", AgentConfig.getDeviceId(this@AgentForegroundService))
            put("model", Build.MODEL ?: "Android")
            put("brand", Build.BRAND ?: "android")
            put("android_version", Build.VERSION.RELEASE ?: "")
            put("sdk", Build.VERSION.SDK_INT)
            put("width", w)
            put("height", h)
            put("battery", lvl)
            put("accessibility", NarciAccessibilityService.isRunning())
            put("projection", projectionGranted)
            put("audio", PermissionHelper.isAudioGranted(this@AgentForegroundService))
        }
    }

    @Suppress("DEPRECATION")
    private fun readScreenMetrics(): Triple<Int, Int, Int> {
        val wm = getSystemService(Context.WINDOW_SERVICE) as WindowManager
        val dm = DisplayMetrics()
        wm.defaultDisplay.getRealMetrics(dm)
        return Triple(dm.widthPixels, dm.heightPixels, dm.densityDpi)
    }

    private fun readBattery(): Pair<Int, Int> {
        val bm = registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
        val level = bm?.getIntExtra(BatteryManager.EXTRA_LEVEL, -1) ?: -1
        val scale = bm?.getIntExtra(BatteryManager.EXTRA_SCALE, 100) ?: 100
        val status = bm?.getIntExtra(BatteryManager.EXTRA_STATUS, -1) ?: -1
        val pct = if (level >= 0 && scale > 0) (level * 100) / scale else -1
        return Pair(pct, status)
    }

    private fun pushLog(line: String) {
        recentLog = line
        broadcastUpdate(state = currentState, log = line)
    }

    private fun broadcastUpdate(state: String, log: String?) {
        val i = Intent(ACTION_STATUS_BROADCAST).apply {
            setPackage(packageName)
            putExtra(EXTRA_STATE, state)
            if (log != null) putExtra(EXTRA_LOG, log)
        }
        sendBroadcast(i)
    }

    private fun createChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val nm = getSystemService(NotificationManager::class.java)
            val ch = NotificationChannel(CHANNEL_ID, "narciFarm 远程控制", NotificationManager.IMPORTANCE_LOW)
            nm.createNotificationChannel(ch)
        }
    }

    private fun updateNotification(text: String) {
        val nm = getSystemService(NotificationManager::class.java)
        nm.notify(NOTIF_ID, buildNotification(text))
    }

    private fun buildNotification(text: String): Notification {
        val pi = PendingIntent.getActivity(
            this,
            0,
            Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
        )
        return Notification.Builder(this, CHANNEL_ID)
            .setContentTitle("narciFarm Agent")
            .setContentText(text)
            .setSmallIcon(R.drawable.ic_launcher_foreground)
            .setContentIntent(pi)
            .setOngoing(true)
            .build()
    }

    override fun onDestroy() {
        hbExecutor.shutdownNow()
        audioStreamer?.stop()
        audioStreamer = null
        streamer?.releaseAll()
        streamer = null
        mediaProjection?.stop()
        mediaProjection = null
        projectionGranted = false
        wsClient?.shutdown()
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null
}
