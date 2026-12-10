package io.narcifarm.agent

import android.accessibilityservice.AccessibilityService
import android.accessibilityservice.GestureDescription
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.graphics.Bitmap
import android.graphics.Path
import android.graphics.Rect
import android.media.AudioManager
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.util.DisplayMetrics
import android.view.Display
import android.view.WindowManager
import android.view.accessibility.AccessibilityEvent
import android.view.accessibility.AccessibilityNodeInfo
import android.view.accessibility.AccessibilityWindowInfo
import java.io.ByteArrayOutputStream
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

class NarciAccessibilityService : AccessibilityService() {

    companion object {
        @Volatile
        var instance: NarciAccessibilityService? = null
            private set

        fun isRunning(): Boolean = instance != null
    }

    private val mainHandler = Handler(Looper.getMainLooper())
    private val gestureLock = Any()
    private val snapExecutor = Executors.newSingleThreadExecutor()

    override fun onServiceConnected() {
        super.onServiceConnected()
        instance = this
    }

    override fun onAccessibilityEvent(event: AccessibilityEvent?) {
        // 按需实时抓取窗口，不在热回调做重操作
    }

    override fun onInterrupt() {
        // 系统偶发回调 onInterrupt 不代表服务已停止，保留 instance 供继续派发
    }

    override fun onUnbind(intent: Intent?): Boolean {
        instance = null
        return super.onUnbind(intent)
    }

    override fun onDestroy() {
        instance = null
        snapExecutor.shutdownNow()
        super.onDestroy()
    }

    @Suppress("DEPRECATION")
    private fun clampPoint(x: Float, y: Float): Pair<Float, Float> {
        val wm = getSystemService(Context.WINDOW_SERVICE) as? WindowManager
        val (widthPx, heightPx) = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R && wm != null) {
            val b = wm.maximumWindowMetrics.bounds
            b.width() to b.height()
        } else {
            val dm = DisplayMetrics()
            wm?.defaultDisplay?.getRealMetrics(dm)
            dm.widthPixels to dm.heightPixels
        }
        val maxW = if (widthPx > 10) (widthPx - 2).toFloat() else 10000f
        val maxH = if (heightPx > 10) (heightPx - 2).toFloat() else 10000f
        return Pair(x.coerceIn(1f, maxW), y.coerceIn(1f, maxH))
    }

    fun performTap(x: Float, y: Float): String? {
        val (cx, cy) = clampPoint(x, y)
        val path = Path().apply { moveTo(cx, cy) }
        val stroke = GestureDescription.StrokeDescription(path, 0L, 60L)
        val err = dispatchSync(GestureDescription.Builder().addStroke(stroke).build(), 2000)
        return err?.let { "(${cx.toInt()},${cy.toInt()}) $it" }
    }

    fun performSwipe(x1: Float, y1: Float, x2: Float, y2: Float, durationMs: Long): String? {
        val (sx, sy) = clampPoint(x1, y1)
        val (exRaw, ey) = clampPoint(x2, y2)
        val ex = if (sx == exRaw && sy == ey) (exRaw + 1f) else exRaw
        val path = Path().apply {
            moveTo(sx, sy)
            lineTo(ex, ey)
        }
        val dur = durationMs.coerceIn(50L, 5000L)
        val stroke = GestureDescription.StrokeDescription(path, 0L, dur)
        val err = dispatchSync(GestureDescription.Builder().addStroke(stroke).build(), dur + 2000)
        return err?.let { "(${sx.toInt()},${sy.toInt()}->${ex.toInt()},${ey.toInt()}) $it" }
    }

    private fun dispatchSync(gesture: GestureDescription, timeoutMs: Long): String? {
        synchronized(gestureLock) {
            var lastErr = "未知错误"
            for (attempt in 0..1) {
                val latch = CountDownLatch(1)
                var resultErr: String? = "手势回调超时"
                mainHandler.post {
                    val started = try {
                        dispatchGesture(gesture, object : GestureResultCallback() {
                            override fun onCompleted(gestureDescription: GestureDescription?) {
                                resultErr = null
                                latch.countDown()
                            }

                            override fun onCancelled(gestureDescription: GestureDescription?) {
                                resultErr = "系统取消手势(动画或界面切换中)"
                                latch.countDown()
                            }
                        }, mainHandler)
                    } catch (e: Throwable) {
                        resultErr = e.message ?: e.javaClass.simpleName
                        false
                    }
                    if (!started) {
                        if (resultErr == "手势回调超时") resultErr = "dispatchGesture返回false"
                        latch.countDown()
                    }
                }
                val finished = latch.await(timeoutMs, TimeUnit.MILLISECONDS)
                if (!finished) {
                    lastErr = "手势执行等待超时"
                } else if (resultErr == null) {
                    try { Thread.sleep(25) } catch (_: Throwable) {}
                    return null
                } else {
                    lastErr = resultErr!!
                }
                if (attempt == 0) {
                    try { Thread.sleep(60) } catch (_: Throwable) {}
                }
            }
            return lastErr
        }
    }

    private fun setClipboardOnMain(text: String): Boolean {
        val apply = {
            val cm = getSystemService(Context.CLIPBOARD_SERVICE) as? ClipboardManager
            cm?.setPrimaryClip(ClipData.newPlainText("narci", text))
            cm != null
        }
        if (Looper.myLooper() == Looper.getMainLooper()) {
            return try { apply() } catch (_: Throwable) { false }
        }
        val latch = CountDownLatch(1)
        var ok = false
        mainHandler.post {
            ok = try { apply() } catch (_: Throwable) { false }
            latch.countDown()
        }
        latch.await(500L, TimeUnit.MILLISECONDS)
        return ok
    }

    private fun isEditableNode(node: AccessibilityNodeInfo): Boolean {
        if (node.isEditable) return true
        val cls = node.className?.toString() ?: ""
        if (cls.contains("EditText", ignoreCase = true) || cls.contains("AutoComplete", ignoreCase = true)) {
            return true
        }
        return node.actionList.any { it.id == AccessibilityNodeInfo.ACTION_SET_TEXT }
    }

    private fun findEditableInTree(root: AccessibilityNodeInfo?): AccessibilityNodeInfo? {
        if (root == null) return null
        val focused = root.findFocus(AccessibilityNodeInfo.FOCUS_INPUT)
        if (focused != null && isEditableNode(focused)) return focused

        val queue = ArrayDeque<Pair<AccessibilityNodeInfo, Int>>()
        queue.addLast(root to 0)
        var visited = 0
        var fallbackCandidate: AccessibilityNodeInfo? = null
        while (queue.isNotEmpty() && visited < 80) {
            val (node, depth) = queue.removeFirst()
            visited++
            if (isEditableNode(node) && node.isVisibleToUser && node.isEnabled) {
                if (node.isFocused) return node
                if (fallbackCandidate == null && node.isFocusable) {
                    fallbackCandidate = node
                }
            }
            if (depth >= 10) continue
            val count = node.childCount.coerceAtMost(32)
            for (i in 0 until count) {
                val child = node.getChild(i) ?: continue
                queue.addLast(child to (depth + 1))
            }
        }
        return fallbackCandidate
    }

    private fun findEditableTarget(): AccessibilityNodeInfo? {
        val globalFocus = super.findFocus(AccessibilityNodeInfo.FOCUS_INPUT)
        if (globalFocus != null && isEditableNode(globalFocus)) return globalFocus

        val activeRoot = rootInActiveWindow
        findEditableInTree(activeRoot)?.let { return it }

        val topAppWindow = windows
            .filter { it.type == AccessibilityWindowInfo.TYPE_APPLICATION && (it.isActive || it.isFocused) }
            .firstOrNull()
        val topRoot = topAppWindow?.root
        if (topRoot != null && topRoot != activeRoot) {
            findEditableInTree(topRoot)?.let { return it }
        }
        return null
    }

    fun performText(text: String): String? {
        val target = findEditableTarget()
            ?: return "未找到可输入文本框，请先点击手机输入框弹出光标"
        if (!target.isFocused) {
            target.performAction(AccessibilityNodeInfo.ACTION_FOCUS)
        }
        val showingHint = Build.VERSION.SDK_INT >= Build.VERSION_CODES.O && target.isShowingHintText
        val cur = if (showingHint) "" else (target.text?.toString() ?: "")
        val rawStart = target.textSelectionStart
        val rawEnd = target.textSelectionEnd
        val selStart = if (rawStart in 0..cur.length) rawStart else cur.length
        val selEnd = if (rawEnd in selStart..cur.length) rawEnd else selStart
        val nextText = cur.substring(0, selStart) + text + cur.substring(selEnd)
        val args = Bundle().apply {
            putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, nextText)
        }
        if (target.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args)) {
            val newPos = (selStart + text.length).coerceIn(0, nextText.length)
            val selArgs = Bundle().apply {
                putInt(AccessibilityNodeInfo.ACTION_ARGUMENT_SELECTION_START_INT, newPos)
                putInt(AccessibilityNodeInfo.ACTION_ARGUMENT_SELECTION_END_INT, newPos)
            }
            target.performAction(AccessibilityNodeInfo.ACTION_SET_SELECTION, selArgs)
            return null
        }
        if (setClipboardOnMain(text)) {
            try { Thread.sleep(30) } catch (_: Throwable) {}
            if (target.performAction(AccessibilityNodeInfo.ACTION_PASTE)) {
                return null
            }
        }
        return "当前输入框不支持直接输入或粘贴"
    }

    private fun performBackspace(): Boolean {
        val target = findEditableTarget() ?: return false
        val showingHint = Build.VERSION.SDK_INT >= Build.VERSION_CODES.O && target.isShowingHintText
        val cur = if (showingHint) "" else (target.text?.toString() ?: "")
        if (cur.isEmpty()) return true
        val rawStart = target.textSelectionStart
        val rawEnd = target.textSelectionEnd
        val selStart = if (rawStart in 0..cur.length) rawStart else cur.length
        val selEnd = if (rawEnd in selStart..cur.length) rawEnd else selStart
        val cutStart: Int
        val cutEnd: Int
        if (selEnd > selStart) {
            cutStart = selStart
            cutEnd = selEnd
        } else if (selStart > 0) {
            cutStart = selStart - 1
            cutEnd = selStart
        } else {
            return true
        }
        val nextText = cur.substring(0, cutStart) + cur.substring(cutEnd)
        val args = Bundle().apply {
            putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, nextText)
        }
        if (!target.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args)) return false
        val selArgs = Bundle().apply {
            putInt(AccessibilityNodeInfo.ACTION_ARGUMENT_SELECTION_START_INT, cutStart)
            putInt(AccessibilityNodeInfo.ACTION_ARGUMENT_SELECTION_END_INT, cutStart)
        }
        target.performAction(AccessibilityNodeInfo.ACTION_SET_SELECTION, selArgs)
        return true
    }

    private fun performEnter(): Boolean {
        val target = findEditableTarget()
        if (target != null && Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            if (target.performAction(AccessibilityNodeInfo.AccessibilityAction.ACTION_IME_ENTER.id)) {
                return true
            }
        }
        return performText("\n") == null
    }

    private fun performMoveCursor(delta: Int): Boolean {
        val target = findEditableTarget() ?: return false
        val showingHint = Build.VERSION.SDK_INT >= Build.VERSION_CODES.O && target.isShowingHintText
        val cur = if (showingHint) "" else (target.text?.toString() ?: "")
        val rawEnd = target.textSelectionEnd
        val pos = if (rawEnd in 0..cur.length) rawEnd else cur.length
        val nextPos = (pos + delta).coerceIn(0, cur.length)
        val selArgs = Bundle().apply {
            putInt(AccessibilityNodeInfo.ACTION_ARGUMENT_SELECTION_START_INT, nextPos)
            putInt(AccessibilityNodeInfo.ACTION_ARGUMENT_SELECTION_END_INT, nextPos)
        }
        return target.performAction(AccessibilityNodeInfo.ACTION_SET_SELECTION, selArgs)
    }

    fun performKey(keycode: Int): Boolean {
        return when (keycode) {
            3 -> performGlobalAction(GLOBAL_ACTION_HOME)
            4 -> performGlobalAction(GLOBAL_ACTION_BACK)
            21 -> performMoveCursor(-1)
            22 -> performMoveCursor(1)
            61 -> performText("\t") == null
            66 -> performEnter()
            67 -> performBackspace()
            187 -> performGlobalAction(GLOBAL_ACTION_RECENTS)
            26 -> {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
                    performGlobalAction(GLOBAL_ACTION_LOCK_SCREEN)
                } else {
                    false
                }
            }
            24 -> {
                val am = getSystemService(Context.AUDIO_SERVICE) as? AudioManager
                am?.adjustVolume(AudioManager.ADJUST_RAISE, AudioManager.FLAG_SHOW_UI)
                true
            }
            25 -> {
                val am = getSystemService(Context.AUDIO_SERVICE) as? AudioManager
                am?.adjustVolume(AudioManager.ADJUST_LOWER, AudioManager.FLAG_SHOW_UI)
                true
            }
            224 -> wakeScreen()
            else -> false
        }
    }

    @Suppress("DEPRECATION")
    fun wakeScreen(): Boolean {
        val pm = getSystemService(Context.POWER_SERVICE) as? PowerManager ?: return false
        if (pm.isInteractive) return false
        val wl = pm.newWakeLock(
            PowerManager.SCREEN_BRIGHT_WAKE_LOCK or PowerManager.ACQUIRE_CAUSES_WAKEUP,
            "narcifarm:wake"
        )
        wl.acquire(2000L)
        if (wl.isHeld) wl.release()
        return true
    }

    fun dumpHierarchyXml(): String {
        val root = rootInActiveWindow ?: return ""
        val sb = StringBuilder(4096)
        sb.append("<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>\n")
        sb.append("<hierarchy rotation=\"0\">\n")
        writeNodeXml(root, sb, 0)
        sb.append("</hierarchy>")
        return sb.toString()
    }

    private fun writeNodeXml(node: AccessibilityNodeInfo?, sb: StringBuilder, index: Int) {
        if (node == null) return
        val rect = Rect()
        node.getBoundsInScreen(rect)
        val bounds = "[${rect.left},${rect.top}][${rect.right},${rect.bottom}]"
        val resId = node.viewIdResourceName ?: ""
        val cls = node.className?.toString() ?: ""
        val pkg = node.packageName?.toString() ?: ""
        val text = node.text?.toString() ?: ""
        val desc = node.contentDescription?.toString() ?: ""
        val password = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) node.isPassword else false

        sb.append("<node index=\"").append(index).append('"')
            .append(" text=\"").append(escapeXml(text)).append('"')
            .append(" resource-id=\"").append(escapeXml(resId)).append('"')
            .append(" class=\"").append(escapeXml(cls)).append('"')
            .append(" package=\"").append(escapeXml(pkg)).append('"')
            .append(" content-desc=\"").append(escapeXml(desc)).append('"')
            .append(" clickable=\"").append(node.isClickable).append('"')
            .append(" enabled=\"").append(node.isEnabled).append('"')
            .append(" checked=\"").append(node.isChecked).append('"')
            .append(" selected=\"").append(node.isSelected).append('"')
            .append(" focused=\"").append(node.isFocused).append('"')
            .append(" focusable=\"").append(node.isFocusable).append('"')
            .append(" scrollable=\"").append(node.isScrollable).append('"')
            .append(" long-clickable=\"").append(node.isLongClickable).append('"')
            .append(" password=\"").append(password).append('"')
            .append(" bounds=\"").append(bounds).append('"')

        val count = node.childCount
        if (count == 0) {
            sb.append(" />\n")
        } else {
            sb.append(">\n")
            for (i in 0 until count) {
                writeNodeXml(node.getChild(i), sb, i)
            }
            sb.append("</node>\n")
        }
    }

    private fun escapeXml(s: String): String {
        val out = StringBuilder(s.length)
        for (ch in s) {
            when (ch) {
                '&' -> out.append("&amp;")
                '<' -> out.append("&lt;")
                '>' -> out.append("&gt;")
                '"' -> out.append("&quot;")
                '\'' -> out.append("&apos;")
                '\n', '\r' -> out.append(' ')
                else -> if (ch.code >= 0x20) out.append(ch)
            }
        }
        return out.toString()
    }

    fun takeScreenshotPng(): ByteArray? {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.R) return null
        val latch = CountDownLatch(1)
        var png: ByteArray? = null
        takeScreenshot(
            Display.DEFAULT_DISPLAY,
            snapExecutor,
            object : TakeScreenshotCallback {
                override fun onSuccess(screenshot: ScreenshotResult) {
                    try {
                        val hw = Bitmap.wrapHardwareBuffer(screenshot.hardwareBuffer, screenshot.colorSpace)
                        if (hw != null) {
                            val sw = hw.copy(Bitmap.Config.ARGB_8888, false)
                            hw.recycle()
                            if (sw != null) {
                                val maxEdge = maxOf(sw.width, sw.height)
                                val outBmp = if (maxEdge > 960) {
                                    val ratio = 960f / maxEdge.toFloat()
                                    val tw = (sw.width * ratio).toInt().coerceAtLeast(180)
                                    val th = (sw.height * ratio).toInt().coerceAtLeast(180)
                                    Bitmap.createScaledBitmap(sw, tw, th, true)
                                } else {
                                    sw
                                }
                                if (outBmp !== sw) sw.recycle()
                                val baos = ByteArrayOutputStream()
                                outBmp.compress(Bitmap.CompressFormat.PNG, 85, baos)
                                png = baos.toByteArray()
                                outBmp.recycle()
                            }
                        }
                        screenshot.hardwareBuffer.close()
                    } catch (_: Throwable) {
                    } finally {
                        latch.countDown()
                    }
                }

                override fun onFailure(errorCode: Int) {
                    latch.countDown()
                }
            }
        )
        latch.await(5000, TimeUnit.MILLISECONDS)
        return png
    }
}
