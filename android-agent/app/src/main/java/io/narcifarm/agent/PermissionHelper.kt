package io.narcifarm.agent

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.PowerManager
import android.provider.Settings
import androidx.core.content.ContextCompat

/**
 * 权限检测与系统设置/厂商自启动页面直达工具。
 * 所有 Android 允许的弹窗 API 与跳转参数均集中于此，避免各 Activity 重复拼装 Intent。
 */
object PermissionHelper {

    fun isNotificationsGranted(context: Context): Boolean {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) return true
        return ContextCompat.checkSelfPermission(
            context,
            Manifest.permission.POST_NOTIFICATIONS
        ) == PackageManager.PERMISSION_GRANTED
    }

    fun isBatteryIgnored(context: Context): Boolean {
        val pm = context.getSystemService(Context.POWER_SERVICE) as? PowerManager ?: return false
        return pm.isIgnoringBatteryOptimizations(context.packageName)
    }

    fun isProjectionGranted(): Boolean = AgentForegroundService.projectionGranted

    fun isAudioGranted(context: Context): Boolean {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) return false
        return ContextCompat.checkSelfPermission(
            context,
            Manifest.permission.RECORD_AUDIO
        ) == PackageManager.PERMISSION_GRANTED
    }

    fun isAccessibilityEnabled(): Boolean = NarciAccessibilityService.isRunning()

    fun coreGrantedCount(context: Context): Int {
        var count = 0
        if (isNotificationsGranted(context)) count++
        if (isBatteryIgnored(context)) count++
        if (isProjectionGranted()) count++
        if (isAccessibilityEnabled()) count++
        return count
    }

    @SuppressLint("BatteryLife")
    fun openBatteryIgnorePopup(activity: Activity) {
        try {
            val intent = Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS).apply {
                data = Uri.parse("package:${activity.packageName}")
            }
            activity.startActivity(intent)
        } catch (_: Throwable) {
            runCatching {
                activity.startActivity(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
            }
        }
    }

    fun openAppDetails(activity: Activity) {
        try {
            val intent = Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS).apply {
                data = Uri.parse("package:${activity.packageName}")
            }
            activity.startActivity(intent)
        } catch (_: Throwable) {}
    }

    /**
     * 附带 AOSP `:settings:fragment_args_key` 高亮目标参数打开系统无障碍页，
     * 在支持该参数的原生/类原生/部分定制系统上可直接高亮/定位「narciFarm 远控代理」。
     */
    fun openAccessibilitySettings(activity: Activity) {
        val targetComponent = ComponentName(
            activity.packageName,
            NarciAccessibilityService::class.java.name
        ).flattenToString()
        val args = Bundle().apply {
            putString(":settings:fragment_args_key", targetComponent)
        }
        val targeted = Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS).apply {
            putExtra(":settings:fragment_args_key", targetComponent)
            putExtra(":settings:show_fragment_args", args)
        }
        try {
            activity.startActivity(targeted)
        } catch (_: Throwable) {
            runCatching { activity.startActivity(Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS)) }
        }
    }

    fun openOemAutoStart(activity: Activity): String {
        val brand = "${Build.MANUFACTURER} ${Build.BRAND}".lowercase()
        val candidates = when {
            brand.contains("xiaomi") || brand.contains("redmi") || brand.contains("poco") -> listOf(
                ComponentName("com.miui.securitycenter", "com.miui.permcenter.autostart.AutoStartManagementActivity"),
                ComponentName("com.miui.powerkeeper", "com.miui.powerkeeper.ui.HiddenAppsConfigActivity")
            )
            brand.contains("oppo") || brand.contains("oneplus") || brand.contains("realme") -> listOf(
                ComponentName("com.coloros.safecenter", "com.coloros.safecenter.permission.startup.StartupAppListActivity"),
                ComponentName("com.coloros.safecenter", "com.coloros.safecenter.startupapp.StartupAppListActivity"),
                ComponentName("com.oplus.battery", "com.oplus.powermanager.fuelgaue.PowerUsageModelActivity")
            )
            brand.contains("vivo") || brand.contains("iqoo") -> listOf(
                ComponentName("com.iqoo.secure", "com.iqoo.secure.ui.phoneoptimize.AddWhiteListActivity"),
                ComponentName("com.vivo.permissionmanager", "com.vivo.permissionmanager.activity.BgStartUpManagerActivity")
            )
            brand.contains("huawei") || brand.contains("honor") -> listOf(
                ComponentName("com.huawei.systemmanager", "com.huawei.systemmanager.startupmgr.ui.StartupNormalAppListActivity"),
                ComponentName("com.huawei.systemmanager", "com.huawei.systemmanager.optimize.process.ProtectActivity"),
                ComponentName("com.hihonor.systemmanager", "com.huawei.systemmanager.startupmgr.ui.StartupNormalAppListActivity")
            )
            brand.contains("samsung") -> listOf(
                ComponentName("com.samsung.android.lool", "com.samsung.android.sm.battery.ui.BatteryActivity")
            )
            else -> emptyList()
        }

        for (comp in candidates) {
            try {
                val intent = Intent().apply { component = comp }
                if (intent.resolveActivity(activity.packageManager) != null) {
                    activity.startActivity(intent)
                    return "已打开厂商后台自启动设置页，请将 narciFarm Agent 设为允许"
                }
            } catch (_: Throwable) {}
        }

        openAppDetails(activity)
        return "未匹配到专属自启动入口，已打开应用详情页（可在省电/权限中设为无限制）"
    }

    fun openXiaomiAntiFraudCast(activity: Activity): String {
        val candidates = listOf(
            ComponentName("com.miui.securitycenter", "com.miui.antispam.ui.activity.AntiSpamMainActivity"),
            ComponentName("com.miui.securitycenter", "com.miui.securityscan.MainActivity"),
            ComponentName("com.miui.securitycenter", "com.miui.privacy.ui.PrivacyMainActivity")
        )
        for (comp in candidates) {
            try {
                val intent = Intent().apply { component = comp }
                if (intent.resolveActivity(activity.packageManager) != null) {
                    activity.startActivity(intent)
                    return "请在手机管家/系统设置进入 电诈防护(Anti-fraud protection) -> 投屏(Casting / Hide private items) 关闭开关"
                }
            } catch (_: Throwable) {}
        }
        try {
            activity.startActivity(Intent(Settings.ACTION_PRIVACY_SETTINGS))
        } catch (_: Throwable) {
            runCatching { activity.startActivity(Intent(Settings.ACTION_SETTINGS)) }
        }
        return "已打开隐私/系统设置：搜索「电诈防护」或「Anti-fraud protection」，关闭「投屏(Casting / Hide private items)」"
    }

    fun oemBrandHint(): String {
        val brand = "${Build.MANUFACTURER} ${Build.BRAND}".lowercase()
        val label = "${Build.MANUFACTURER} ${Build.MODEL}".trim()
        return when {
            brand.contains("xiaomi") || brand.contains("redmi") || brand.contains("poco") ->
                "当前机型 ($label · 小米/HyperOS)：若第 5 步无障碍置灰，先点「1. 解除受限设置」；若相册/微信投屏高清变模糊，请完成第 7 步在设置搜索「电诈防护 / Anti-fraud protection」关闭「投屏 / Casting (Hide private items)」。"
            brand.contains("oppo") || brand.contains("oneplus") || brand.contains("realme") ->
                "当前机型 ($label · ColorOS)：若无障碍提示受限，先点「1. 解除受限设置」-> 右上角菜单允许受限设置，并在「自启动」中勾选允许。"
            brand.contains("vivo") || brand.contains("iqoo") ->
                "当前机型 ($label · OriginOS)：先开启前 3 项弹窗授权，再到第 4 步「已下载的服务」中启用 narciFarm 远控代理。"
            brand.contains("huawei") || brand.contains("honor") ->
                "当前机型 ($label · 华为/荣耀)：完成前 3 项授权后，开启无障碍并建议在应用启动管理关闭自动管理、允许后台活动。"
            else ->
                "当前机型 ($label)：前 3 项可直接通过系统弹窗同意；第 4 项无障碍受系统安全限制，若无法拨动开关请先点「1. 解除受限设置」。"
        }
    }
}
