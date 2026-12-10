package io.narcifarm.agent

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.media.projection.MediaProjectionManager
import android.os.Build
import android.os.Bundle
import android.widget.Button
import android.widget.TextView
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat

class PermissionWizardActivity : AppCompatActivity() {

    private lateinit var tvProgress: TextView
    private lateinit var tvBrandHint: TextView
    private lateinit var tvNotifStatus: TextView
    private lateinit var tvBatStatus: TextView
    private lateinit var tvProjStatus: TextView
    private lateinit var tvAudioStatus: TextView
    private lateinit var tvA11yStatus: TextView
    private lateinit var tvOemStatus: TextView
    private lateinit var tvAntiFraudStatus: TextView
    private lateinit var btnNotif: Button
    private lateinit var btnBat: Button
    private lateinit var btnProj: Button
    private lateinit var btnAudio: Button
    private lateinit var btnWizAuto: Button

    private var autoAdvancing = false
    private var audioPrompted = false

    private val notifLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { _ ->
        refreshUi()
        if (autoAdvancing) {
            window.decorView.postDelayed({ if (autoAdvancing) advanceNextStep() }, 250)
        }
    }

    private val audioLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { _ ->
        audioPrompted = true
        refreshUi()
        if (autoAdvancing) {
            window.decorView.postDelayed({ if (autoAdvancing) advanceNextStep() }, 250)
        }
    }

    private val projLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { res ->
        if (res.resultCode == Activity.RESULT_OK && res.data != null) {
            val svcIntent = Intent(this, AgentForegroundService::class.java).apply {
                action = AgentForegroundService.ACTION_SET_PROJECTION
                putExtra(AgentForegroundService.EXTRA_PROJ_CODE, res.resultCode)
                putExtra(AgentForegroundService.EXTRA_PROJ_DATA, res.data)
            }
            ContextCompat.startForegroundService(this, svcIntent)
            window.decorView.postDelayed({
                refreshUi()
                if (autoAdvancing) advanceNextStep()
            }, 400)
        } else {
            autoAdvancing = false
            Toast.makeText(this, "已取消录屏授权，可随时重新点击授权", Toast.LENGTH_SHORT).show()
            refreshUi()
        }
    }

    private val statusReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) {
            refreshUi()
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_permission_wizard)

        tvProgress = findViewById(R.id.tv_wiz_progress)
        tvBrandHint = findViewById(R.id.tv_wiz_brand_hint)
        tvNotifStatus = findViewById(R.id.tv_step_notif_status)
        tvBatStatus = findViewById(R.id.tv_step_bat_status)
        tvProjStatus = findViewById(R.id.tv_step_proj_status)
        tvAudioStatus = findViewById(R.id.tv_step_audio_status)
        tvA11yStatus = findViewById(R.id.tv_step_a11y_status)
        tvOemStatus = findViewById(R.id.tv_step_oem_status)
        tvAntiFraudStatus = findViewById(R.id.tv_step_antifraud_status)
        btnNotif = findViewById(R.id.btn_step_notif)
        btnBat = findViewById(R.id.btn_step_bat)
        btnProj = findViewById(R.id.btn_step_proj)
        btnAudio = findViewById(R.id.btn_step_audio)
        btnWizAuto = findViewById(R.id.btn_wiz_auto)

        tvBrandHint.text = PermissionHelper.oemBrandHint()

        findViewById<Button>(R.id.btn_wiz_back).setOnClickListener { finish() }

        btnNotif.setOnClickListener {
            autoAdvancing = false
            requestNotifications()
        }

        btnBat.setOnClickListener {
            autoAdvancing = false
            PermissionHelper.openBatteryIgnorePopup(this)
        }

        btnProj.setOnClickListener {
            autoAdvancing = false
            launchProjectionPopup()
        }

        btnAudio.setOnClickListener {
            autoAdvancing = false
            requestAudioPermission()
        }

        findViewById<Button>(R.id.btn_step_restricted).setOnClickListener {
            autoAdvancing = false
            PermissionHelper.openAppDetails(this)
        }

        findViewById<Button>(R.id.btn_step_a11y).setOnClickListener {
            autoAdvancing = false
            PermissionHelper.openAccessibilitySettings(this)
        }

        findViewById<Button>(R.id.btn_step_oem).setOnClickListener {
            autoAdvancing = false
            tvOemStatus.text = PermissionHelper.openOemAutoStart(this)
        }

        findViewById<Button>(R.id.btn_step_antifraud).setOnClickListener {
            autoAdvancing = false
            tvAntiFraudStatus.text = PermissionHelper.openXiaomiAntiFraudCast(this)
        }

        btnWizAuto.setOnClickListener {
            if (PermissionHelper.coreGrantedCount(this) == 4) {
                finish()
                return@setOnClickListener
            }
            autoAdvancing = true
            audioPrompted = false
            advanceNextStep()
        }

        refreshUi()
    }

    @SuppressLint("UnspecifiedRegisterReceiverFlag")
    override fun onResume() {
        super.onResume()
        val filter = IntentFilter(AgentForegroundService.ACTION_STATUS_BROADCAST)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            registerReceiver(statusReceiver, filter, Context.RECEIVER_NOT_EXPORTED)
        } else {
            registerReceiver(statusReceiver, filter)
        }
        refreshUi()
        if (autoAdvancing) {
            window.decorView.postDelayed({
                if (autoAdvancing) advanceNextStep()
            }, 350)
        }
    }

    override fun onPause() {
        super.onPause()
        try { unregisterReceiver(statusReceiver) } catch (_: Throwable) {}
    }

    private fun requestNotifications() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            notifLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
        } else {
            refreshUi()
        }
    }

    private fun requestAudioPermission() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            audioLauncher.launch(Manifest.permission.RECORD_AUDIO)
        } else {
            Toast.makeText(this, "当前系统低于 Android 10，不支持内录声音同步", Toast.LENGTH_SHORT).show()
            refreshUi()
        }
    }

    private fun launchProjectionPopup() {
        val mpm = getSystemService(Context.MEDIA_PROJECTION_SERVICE) as MediaProjectionManager
        projLauncher.launch(mpm.createScreenCaptureIntent())
    }

    private fun advanceNextStep() {
        if (!PermissionHelper.isNotificationsGranted(this)) {
            requestNotifications()
            return
        }
        if (!PermissionHelper.isBatteryIgnored(this)) {
            PermissionHelper.openBatteryIgnorePopup(this)
            return
        }
        if (!PermissionHelper.isProjectionGranted()) {
            launchProjectionPopup()
            return
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q &&
            !PermissionHelper.isAudioGranted(this) &&
            !audioPrompted
        ) {
            audioPrompted = true
            audioLauncher.launch(Manifest.permission.RECORD_AUDIO)
            return
        }
        if (!PermissionHelper.isAccessibilityEnabled()) {
            autoAdvancing = false
            Toast.makeText(
                this,
                "请开启「narciFarm 远控代理」无障碍；若置灰请先点“1. 解除受限设置”",
                Toast.LENGTH_LONG
            ).show()
            PermissionHelper.openAccessibilitySettings(this)
            return
        }
        autoAdvancing = false
        refreshUi()
        Toast.makeText(this, "核心权限已全部就绪", Toast.LENGTH_SHORT).show()
    }

    private fun refreshUi() {
        val nOk = PermissionHelper.isNotificationsGranted(this)
        val bOk = PermissionHelper.isBatteryIgnored(this)
        val pOk = PermissionHelper.isProjectionGranted()
        val auOk = PermissionHelper.isAudioGranted(this)
        val aOk = PermissionHelper.isAccessibilityEnabled()
        val ready = PermissionHelper.coreGrantedCount(this)

        tvProgress.text = "$ready / 4 就绪"
        tvProgress.setTextColor(getColor(if (ready == 4) R.color.status_ok else R.color.accent_teal))

        tvNotifStatus.text = if (nOk) "已授权" else "未授权"
        tvNotifStatus.setTextColor(getColor(if (nOk) R.color.status_ok else R.color.status_warn))
        btnNotif.text = if (nOk) "已就绪" else "弹窗允许"
        btnNotif.isEnabled = !nOk

        tvBatStatus.text = if (bOk) "已开启后台保活" else "未开启"
        tvBatStatus.setTextColor(getColor(if (bOk) R.color.status_ok else R.color.status_warn))
        btnBat.text = if (bOk) "已就绪" else "弹窗允许"
        btnBat.isEnabled = !bOk

        tvProjStatus.text = if (pOk) "已授权" else "未授权"
        tvProjStatus.setTextColor(getColor(if (pOk) R.color.status_ok else R.color.status_warn))
        btnProj.text = if (pOk) "重新授权" else "弹窗授权"

        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) {
            tvAudioStatus.text = "Android 10+ 可用（当前不支持）"
            tvAudioStatus.setTextColor(getColor(R.color.ink_muted))
            btnAudio.isEnabled = false
        } else {
            tvAudioStatus.text = if (auOk) "已允许声音同步" else "未授权（可选，同步手机声音到电脑）"
            tvAudioStatus.setTextColor(getColor(if (auOk) R.color.status_ok else R.color.ink_muted))
            btnAudio.text = if (auOk) "已就绪" else "弹窗允许"
            btnAudio.isEnabled = !auOk
        }

        tvA11yStatus.text = if (aOk) "已开启" else "未开启"
        tvA11yStatus.setTextColor(getColor(if (aOk) R.color.status_ok else R.color.status_warn))

        btnWizAuto.text = if (ready == 4) "完成并返回控制台" else "自动推进下一步 ($ready/4)"
    }
}
