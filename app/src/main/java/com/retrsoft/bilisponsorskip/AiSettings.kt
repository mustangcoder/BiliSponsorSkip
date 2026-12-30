package com.retrsoft.bilisponsorskip

import android.app.Activity
import android.app.AlertDialog
import android.content.res.ColorStateList
import android.content.Context
import android.text.InputType
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.Switch
import android.widget.TextView
import android.widget.Toast
import java.lang.ref.WeakReference
import java.security.SecureRandom
import kotlin.concurrent.thread

// 不通过模块的导出广播同步令牌。配置只对当前 B 站应用生效。
internal class AiSettings(context: Context) {
    private val prefs = context.getSharedPreferences("bss_ai", Context.MODE_PRIVATE)

    private val personal = BuildConfig.AI_URL.isNotEmpty()

    @Volatile
    var config = AiConfig(
        if (personal) prefs.getBoolean("personal_enabled", false) else prefs.getBoolean("enabled", false),
        if (personal) BuildConfig.AI_URL else prefs.getString("url", "").orEmpty(),
        prefs.getString(if (personal) "device_token" else "token", "").orEmpty(),
    )
        private set

    var changed: (() -> Unit)? = null

    var diagnosticsChanged: ((Boolean) -> Unit)? = null
    var diagnosticsEnabled = prefs.getBoolean("show_diagnostics", false)
        private set
    private var rowSwitch = WeakReference<Switch>(null)

    // 只更改本地显示偏好，不重新配对，也不清空播放器的识别会话。
    private fun diagnosticSwitch(context: Context): Switch = Switch(context).apply {
        val dp = resources.displayMetrics.density
        text = "诊断面板"
        textSize = 13f
        gravity = Gravity.CENTER_VERTICAL
        switchPadding = (6 * dp).toInt()
        minHeight = (48 * dp).toInt()
        isSaveEnabled = false
        isChecked = diagnosticsEnabled
        val colors = arrayOf(intArrayOf(android.R.attr.state_checked), intArrayOf())
        trackTintList = ColorStateList(colors, intArrayOf(0x88FB7299.toInt(), 0x66818A91))
        thumbTintList = ColorStateList(colors, intArrayOf(0xFFFB7299.toInt(), 0xFFF1F2F3.toInt()))
        setOnCheckedChangeListener { _, checked ->
            if (diagnosticsEnabled == checked) return@setOnCheckedChangeListener
            diagnosticsEnabled = checked
            prefs.edit().putBoolean("show_diagnostics", checked).apply()
            diagnosticsChanged?.invoke(checked)
        }
    }

    fun bindDiagnostics(row: View, isAiEntry: Boolean) {
        val frame = row.findViewById<ViewGroup>(android.R.id.widget_frame) ?: return
        val existing = frame.findViewWithTag<Switch>("bss_diagnostics")
        if (!isAiEntry) {
            // 宿主复用偏好行时撤掉本模块的开关，保留原有控件。
            if (existing != null) {
                if (rowSwitch.get() === existing) rowSwitch.clear()
                frame.removeView(existing)
                if (frame.childCount == 0) frame.visibility = View.GONE
            }
            return
        }
        val toggle = existing ?: diagnosticSwitch(row.context).apply {
            tag = "bss_diagnostics"
            frame.addView(this, ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT)
        }
        row.findViewById<TextView>(android.R.id.title)?.let {
            toggle.setTextColor(it.textColors)
        }
        rowSwitch = WeakReference(toggle)
        toggle.isChecked = diagnosticsEnabled
        frame.visibility = View.VISIBLE
    }

    fun show(activity: Activity) {
        val initial = config
        val padding = (20 * activity.resources.displayMetrics.density).toInt()
        val enabled = Switch(activity).apply {
            text = "启用 AI 广告识别"
            isChecked = initial.enabled
        }
        val url = EditText(activity).apply {
            hint = "服务地址，例如 https://skip.example.com"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            isSingleLine = true
            setText(initial.url)
        }
        val token = EditText(activity).apply {
            hint = "客户端令牌（非 DeepSeek 密钥）"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
            isSingleLine = true
            isSaveEnabled = false
            if (initial.token.isNotEmpty()) hint = "已保存令牌，留空则继续使用"
        }
        val body = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(padding, padding, padding, padding)
            addView(enabled)
            // 旧版宿主没有右侧控件容器时，仍可从 AI 设置中独立开关面板。
            if (rowSwitch.get()?.isShown != true) addView(diagnosticSwitch(activity))
            addView(TextView(activity).apply {
                text = (if (personal) "首次开启会自动绑定本机。\n" else "仅填写你信任的 HTTPS 地址。\n") +
                    "请求识别时向自建服务发送 BV 号、分 P 编号及可用的公开标题、UP 主昵称和 UID。优先复用已有标记，缺少标记时转录公开音频并交给模型分析。跳过方式沿用“赞助/恰饭”设置。"

            })
            if (!personal) {
                addView(url)
                addView(token)
            }
        }
        val dialog = AlertDialog.Builder(activity)
            .setTitle("AI 广告识别")
            .setView(ScrollView(activity).apply { addView(body) })
            .setNegativeButton("取消", null)
            .setPositiveButton("保存", null)
            .create()
        dialog.window?.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        dialog.show()
        dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener {
            if (personal) {
                if (!enabled.isChecked) {
                    prefs.edit().putBoolean("personal_enabled", false).apply()
                    config = initial.copy(enabled = false)
                    changed?.invoke()
                    dialog.dismiss()
                    return@setOnClickListener
                }
                val save = dialog.getButton(AlertDialog.BUTTON_POSITIVE)
                save.isEnabled = false
                save.text = "正在连接…"
                enabled.isEnabled = false
                thread(name = "BiliSponsorSkip-pair", isDaemon = true) {
                    val next = runCatching {
                        val device = prefs.getString("device_token", "").orEmpty().ifEmpty {
                            val bytes = ByteArray(32).also { SecureRandom().nextBytes(it) }
                            val token = bytes.joinToString("") { "%02x".format(it.toInt() and 255) }
                            check(prefs.edit().putString("device_token", token).commit())
                            token
                        }
                        initial.copy(enabled = true, token = device)
                    }.getOrNull()
                    val status = next?.let { runCatching { pairDevice(it) }.getOrNull() }
                    activity.runOnUiThread {
                        if (!dialog.isShowing || activity.isFinishing || activity.isDestroyed) return@runOnUiThread
                        if (status == 204) {
                            prefs.edit().putBoolean("personal_enabled", true).apply()
                            config = next
                            changed?.invoke()
                            dialog.dismiss()
                            Toast.makeText(activity, "已连接，AI 广告识别已开启", Toast.LENGTH_SHORT).show()
                        } else {
                            save.isEnabled = true
                            save.text = "重试"
                            enabled.isEnabled = true
                            val message = when (status) {
                                403 -> "已绑定其他安装，请先重置设备授权"
                                401 -> "配对码已失效，请更新个人安装包"
                                else -> "暂时无法连接识别服务，请检查网络后重试"
                            }
                            Toast.makeText(activity, message, Toast.LENGTH_LONG).show()
                        }
                    }
                }
                return@setOnClickListener
            }
            val address = url.text.toString().trim().trimEnd('/')
            val credential = token.text.toString().trim().ifEmpty {
                if (address == initial.url) initial.token else ""
            }
            val next = AiConfig(enabled.isChecked, address, credential)
            if (next.enabled && !next.active) {
                Toast.makeText(activity, "请输入 HTTPS 服务地址和至少 24 位客户端令牌", Toast.LENGTH_LONG).show()
                return@setOnClickListener
            }
            prefs.edit().putBoolean("enabled", next.enabled).putString("url", next.url)
                .putString("token", next.token).apply()
            config = next
            changed?.invoke()
            dialog.dismiss()
        }
    }
}
