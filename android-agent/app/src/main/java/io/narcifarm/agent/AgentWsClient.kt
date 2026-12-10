package io.narcifarm.agent

import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import okio.ByteString.Companion.toByteString
import org.json.JSONObject
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

class AgentWsClient(
    private val buildHello: () -> JSONObject,
    private val onCommand: (id: String, action: String, params: JSONObject) -> Unit,
    private val onState: (connected: Boolean, label: String) -> Unit,
    private val onLog: (String) -> Unit
) {
    private val http = OkHttpClient.Builder()
        .pingInterval(15, TimeUnit.SECONDS)
        .retryOnConnectionFailure(true)
        .build()

    private val cmdExecutor = Executors.newCachedThreadPool()
    private val scheduler: ScheduledExecutorService = Executors.newSingleThreadScheduledExecutor()
    private val stopped = AtomicBoolean(false)

    @Volatile
    private var ws: WebSocket? = null
    @Volatile
    private var targetUrl: String = ""
    @Volatile
    private var reconnectAttempts = 0

    fun connect(wsUrl: String) {
        stopped.set(false)
        targetUrl = wsUrl
        reconnectAttempts = 0
        openSocket()
    }

    private fun openSocket() {
        if (stopped.get() || targetUrl.isBlank()) return
        onState(false, "CONNECTING")
        onLog("[ws] 正在连接: ${targetUrl.substringBefore('?')}")
        val req = Request.Builder().url(targetUrl).build()
        ws = http.newWebSocket(req, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                reconnectAttempts = 0
                onState(true, "ONLINE")
                onLog("[ws] 已连接中心控制台")
                try {
                    webSocket.send(buildHello().toString())
                } catch (e: Throwable) {
                    onLog("[ws] 发送 hello 失败: ${e.message}")
                }
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                try {
                    val obj = JSONObject(text)
                    val type = obj.optString("type")
                    when (type) {
                        "cmd" -> {
                            val id = obj.optString("id")
                            val action = obj.optString("action")
                            val params = obj.optJSONObject("params") ?: JSONObject()
                            cmdExecutor.execute { onCommand(id, action, params) }
                        }
                        "welcome" -> {
                            onLog("[ws] 注册成功: ${obj.optString("serial")}")
                        }
                        "error" -> {
                            onLog("[ws] 中心拒绝: ${obj.optString("msg")}")
                        }
                    }
                } catch (e: Throwable) {
                    onLog("[ws] 解析消息失败: ${e.message}")
                }
            }

            override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                webSocket.close(1000, null)
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                onState(false, "OFFLINE")
                if (code == 4401) {
                    onLog("[ws] 配对密钥无效 (4401)，已停止重连")
                    stopped.set(true)
                } else {
                    onLog("[ws] 连接已关闭 ($code ${reason})")
                    scheduleReconnect()
                }
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                onState(false, "OFFLINE")
                onLog("[ws] 连接断开: ${t.message ?: t.javaClass.simpleName}")
                scheduleReconnect()
            }
        })
    }

    private fun scheduleReconnect() {
        if (stopped.get()) return
        reconnectAttempts += 1
        val delaySec = (reconnectAttempts * 2L).coerceAtMost(10L)
        onLog("[ws] ${delaySec} 秒后自动重连...")
        scheduler.schedule({
            if (!stopped.get()) openSocket()
        }, delaySec, TimeUnit.SECONDS)
    }

    fun sendJson(obj: JSONObject): Boolean {
        return ws?.send(obj.toString()) == true
    }

    fun queueSize(): Long = ws?.queueSize() ?: 0L

    fun sendBinary(bytes: ByteArray): Boolean {
        return ws?.send(bytes.toByteString(0, bytes.size)) == true
    }

    fun disconnect() {
        stopped.set(true)
        try { ws?.close(1000, "user_stop") } catch (_: Throwable) {}
        ws = null
        onState(false, "OFFLINE")
    }

    fun shutdown() {
        disconnect()
        cmdExecutor.shutdownNow()
        scheduler.shutdownNow()
        http.dispatcher.executorService.shutdown()
    }
}
