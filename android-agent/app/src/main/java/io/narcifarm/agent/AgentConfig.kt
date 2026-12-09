package io.narcifarm.agent

import android.annotation.SuppressLint
import android.content.Context
import android.net.Uri
import android.os.Build
import android.provider.Settings
import java.util.UUID

object AgentConfig {
    private const val PREFS = "narcifarm_agent_prefs"
    private const val KEY_URL = "server_url"
    private const val KEY_TOKEN = "token"
    private const val KEY_DEVICE_ID = "device_id"

    @SuppressLint("HardwareIds")
    fun getDeviceId(context: Context): String {
        val sp = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        var id = sp.getString(KEY_DEVICE_ID, null)
        if (id.isNullOrBlank()) {
            val tag = (Build.MODEL ?: "android").replace(Regex("[^A-Za-z0-9_-]"), "").take(8)
            val androidId = runCatching {
                Settings.Secure.getString(context.contentResolver, Settings.Secure.ANDROID_ID)
            }.getOrNull()?.replace(Regex("[^A-Za-z0-9]"), "").orEmpty()
            val suffix = if (androidId.length >= 4) {
                androidId.takeLast(8)
            } else {
                UUID.randomUUID().toString().replace("-", "").take(8)
            }
            id = "${tag}_${suffix}"
            sp.edit().putString(KEY_DEVICE_ID, id).apply()
        }
        return id
    }

    fun getServerUrl(context: Context): String {
        val sp = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        return sp.getString(KEY_URL, "") ?: ""
    }

    fun getToken(context: Context): String {
        val sp = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        return sp.getString(KEY_TOKEN, "") ?: ""
    }

    fun saveConnection(context: Context, url: String, token: String) {
        val cleanUrl = url.trim().trimEnd('/')
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            .edit()
            .putString(KEY_URL, cleanUrl)
            .putString(KEY_TOKEN, token.trim())
            .apply()
    }

    fun buildWsUrl(serverUrl: String, token: String): String {
        val trimmed = serverUrl.trim().trimEnd('/')
        val base = when {
            trimmed.startsWith("https://", ignoreCase = true) ->
                "wss://" + trimmed.substring(8)
            trimmed.startsWith("http://", ignoreCase = true) ->
                "ws://" + trimmed.substring(7)
            trimmed.startsWith("ws://", ignoreCase = true) || trimmed.startsWith("wss://", ignoreCase = true) ->
                trimmed
            else -> "ws://$trimmed"
        }
        val cleanBase = if (base.endsWith("/ws/mobile-agent")) base else "$base/ws/mobile-agent"
        return "$cleanBase?token=${Uri.encode(token.trim())}"
    }

    fun parseConnectUri(raw: String): Pair<String, String>? {
        val text = raw.trim()
        if (text.startsWith("narcifarm://", ignoreCase = true)) {
            val uri = Uri.parse(text)
            val url = uri.getQueryParameter("url") ?: return null
            val token = uri.getQueryParameter("token") ?: ""
            return Pair(url.trim(), token.trim())
        }
        if (text.startsWith("http://", ignoreCase = true) || text.startsWith("https://", ignoreCase = true)) {
            return Pair(text, "")
        }
        return null
    }
}
