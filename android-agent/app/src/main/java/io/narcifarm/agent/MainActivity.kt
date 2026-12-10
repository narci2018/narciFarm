package io.narcifarm.agent

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.media.projection.MediaProjectionManager
import android.os.Build
import android.os.Bundle
import android.widget.Button
import android.widget.EditText
import android.widget.TextView
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import com.journeyapps.barcodescanner.ScanContract
import com.journeyapps.barcodescanner.ScanOptions

class MainActivity : AppCompatActivity() {

    private lateinit var tvDeviceId: TextView
    private lateinit var tvConnBadge: TextView
    private lateinit var etServerUrl: EditText
    private lateinit var etToken: EditText
    private lateinit var tvPermA11y: TextView
    private lateinit var tvPermProj: TextView
    private lateinit var tvPermBat: TextView
    private lateinit var btnConnectToggle: Button
    private lateinit var tvLogs: TextView

    private val logLines = ArrayDeque<String>(60)

    private val qrLauncher = registerForActivityResult(ScanContract()) { res ->
        val raw = res?.contents ?: return@registerForActivityResult
        val parsed = AgentConfig.parseConnectUri(raw)
        if (parsed != null) {
            etServerUrl.setText(parsed.first)
            if (parsed.second.isNotBlank()) etToken.setText(parsed.second)
            AgentConfig.saveConnection(this, etServerUrl.text.toString(), etToken.text.toString())
            appendLog("[qr] 已扫码填入中心地址: ${parsed.first}")
        } else {
            Toast.makeText(this, "二维码格式未识别", Toast.LENGTH_SHORT).show()
        }
    }

    private val projLauncher = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { res ->
        if (res.resultCode == Activity.RESULT_OK && res.data != null) {
            val svcIntent = Intent(this, AgentForegroundService::class.java).apply {
                action = AgentForegroundService.ACTION_SET_PROJECTION
                putExtra(AgentForegroundService.EXTRA_PROJ_CODE, res.resultCode)
                putExtra(AgentForegroundService.EXTRA_PROJ_DATA, res.data)
            }
            ContextCompat.startForegroundService(this, svcIntent)
            appendLog("[perm] 已获取录屏授权")
        } else {
            appendLog("[perm] 用户取消了录屏授权")
        }
        refreshPermissions()
    }

    private val statusReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) {
            val state = intent?.getStringExtra(AgentForegroundService.EXTRA_STATE)
            val log = intent?.getStringExtra(AgentForegroundService.EXTRA_LOG)
            if (!log.isNullOrBlank()) appendLog(log)
            if (!state.isNullOrBlank()) updateConnectionUi(state)
            refreshPermissions()
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        tvDeviceId = findViewById(R.id.tv_device_id)
        tvConnBadge = findViewById(R.id.tv_conn_badge)
        etServerUrl = findViewById(R.id.et_server_url)
        etToken = findViewById(R.id.et_token)
        tvPermA11y = findViewById(R.id.tv_perm_a11y)
        tvPermProj = findViewById(R.id.tv_perm_proj)
        tvPermBat = findViewById(R.id.tv_perm_bat)
        btnConnectToggle = findViewById(R.id.btn_connect_toggle)
        tvLogs = findViewById(R.id.tv_logs)

        tvDeviceId.text = "apk:${AgentConfig.getDeviceId(this)}"
        etServerUrl.setText(AgentConfig.getServerUrl(this))
        etToken.setText(AgentConfig.getToken(this))
        handleDeepLink(intent)

        val initPerms = mutableListOf<String>()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS)
            != PackageManager.PERMISSION_GRANTED
        ) {
            initPerms.add(Manifest.permission.POST_NOTIFICATIONS)
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO)
            != PackageManager.PERMISSION_GRANTED
        ) {
            initPerms.add(Manifest.permission.RECORD_AUDIO)
        }
        if (initPerms.isNotEmpty()) {
            requestPermissions(initPerms.toTypedArray(), 101)
        }

        findViewById<Button>(R.id.btn_scan_qr).setOnClickListener {
            val opts = ScanOptions().apply {
                setPrompt("请扫描 narciFarm 控制台显示的连接二维码")
                setBeepEnabled(false)
                setOrientationLocked(true)
            }
            qrLauncher.launch(opts)
        }

        findViewById<Button>(R.id.btn_perm_a11y).setOnClickListener {
            PermissionHelper.openAccessibilitySettings(this)
        }

        findViewById<Button>(R.id.btn_perm_app_details).setOnClickListener {
            PermissionHelper.openAppDetails(this)
        }

        findViewById<Button>(R.id.btn_perm_proj).setOnClickListener {
            val mpm = getSystemService(Context.MEDIA_PROJECTION_SERVICE) as MediaProjectionManager
            projLauncher.launch(mpm.createScreenCaptureIntent())
        }

        findViewById<Button>(R.id.btn_perm_bat).setOnClickListener {
            PermissionHelper.openBatteryIgnorePopup(this)
        }

        findViewById<Button>(R.id.btn_perm_autostart).setOnClickListener {
            val msg = PermissionHelper.openOemAutoStart(this)
            appendLog("[oem] $msg")
        }

        findViewById<Button>(R.id.btn_perm_antifraud).setOnClickListener {
            val msg = PermissionHelper.openXiaomiAntiFraudCast(this)
            appendLog("[oem] $msg")
        }

        findViewById<Button>(R.id.btn_perm_wizard).setOnClickListener {
            startActivity(Intent(this, PermissionWizardActivity::class.java))
        }

        btnConnectToggle.setOnClickListener {
            if (AgentForegroundService.currentState != "OFFLINE") {
                val i = Intent(this, AgentForegroundService::class.java).apply {
                    action = AgentForegroundService.ACTION_STOP
                }
                startService(i)
            } else {
                val url = etServerUrl.text.toString().trim()
                val token = etToken.text.toString().trim()
                if (url.isBlank() || token.isBlank()) {
                    Toast.makeText(this, "请先扫码或输入中心地址与配对密钥", Toast.LENGTH_SHORT).show()
                    return@setOnClickListener
                }
                AgentConfig.saveConnection(this, url, token)
                val i = Intent(this, AgentForegroundService::class.java).apply {
                    action = AgentForegroundService.ACTION_START
                    putExtra(AgentForegroundService.EXTRA_URL, url)
                    putExtra(AgentForegroundService.EXTRA_TOKEN, token)
                }
                ContextCompat.startForegroundService(this, i)
            }
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        handleDeepLink(intent)
    }

    private fun handleDeepLink(intent: Intent?) {
        val dataStr = intent?.dataString ?: return
        val parsed = AgentConfig.parseConnectUri(dataStr) ?: return
        etServerUrl.setText(parsed.first)
        if (parsed.second.isNotBlank()) etToken.setText(parsed.second)
        AgentConfig.saveConnection(this, etServerUrl.text.toString(), etToken.text.toString())
        appendLog("[link] 已解析连接地址: ${parsed.first}")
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
        refreshPermissions()
        updateConnectionUi(AgentForegroundService.currentState)
    }

    override fun onPause() {
        super.onPause()
        try { unregisterReceiver(statusReceiver) } catch (_: Throwable) {}
    }

    private fun refreshPermissions() {
        val a11yOn = PermissionHelper.isAccessibilityEnabled()
        tvPermA11y.text = if (a11yOn) "无障碍控制: 已开启" else "无障碍控制: 未开启（必填）"
        tvPermA11y.setTextColor(getColor(if (a11yOn) R.color.status_ok else R.color.status_warn))

        val projOn = PermissionHelper.isProjectionGranted()
        tvPermProj.text = if (projOn) "实时投屏授权: 已授权" else "实时投屏授权: 未授权（投屏必选）"
        tvPermProj.setTextColor(getColor(if (projOn) R.color.status_ok else R.color.status_warn))

        val batOk = PermissionHelper.isBatteryIgnored(this)
        tvPermBat.text = if (batOk) "后台保活白名单: 已开启" else "后台保活白名单: 未开启（建议）"
        tvPermBat.setTextColor(getColor(if (batOk) R.color.status_ok else R.color.ink_muted))
    }

    private fun updateConnectionUi(state: String) {
        tvConnBadge.text = state
        val colorRes = when (state) {
            "ONLINE" -> R.color.status_ok
            "CONNECTING" -> R.color.status_warn
            else -> R.color.ink_muted
        }
        tvConnBadge.setTextColor(getColor(colorRes))
        btnConnectToggle.text = if (state == "OFFLINE") "连接并接入控制中心" else "断开连接"
    }

    private fun appendLog(line: String) {
        if (logLines.size >= 50) logLines.removeFirst()
        logLines.addLast(line)
        tvLogs.text = logLines.joinToString("\n")
    }
}
