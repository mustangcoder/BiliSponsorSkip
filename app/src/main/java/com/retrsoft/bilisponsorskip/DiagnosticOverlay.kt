package com.retrsoft.bilisponsorskip

import android.app.Activity
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.text.SpannableStringBuilder
import android.text.Spanned
import android.text.style.ForegroundColorSpan
import android.text.style.StyleSpan
import android.util.TypedValue
import android.view.Gravity
import android.view.ViewGroup
import android.widget.FrameLayout
import android.widget.TextView
import java.lang.ref.WeakReference
import kotlin.math.roundToInt

// 复用宿主的前台页面回调，设置和首页不显示播放器信息。
internal class DiagnosticOverlay(
    private val status: () -> PlaybackStatus,
) {
    private var panel: StatusPanel? = null
    private var current = WeakReference<Activity>(null)
    var enabled = false
        set(value) {
            if (field == value) return
            field = value
            refresh()
        }

    fun onActivityResumed(activity: Activity) {
        if (current.get() === activity) return
        current = WeakReference(activity)
        refresh()
    }

    fun onActivityPaused(activity: Activity) {
        if (current.get() !== activity) return
        current.clear()
        refresh()
    }

    private fun refresh() {
        panel?.let {
            it.label.removeCallbacks(it)
            (it.label.parent as? ViewGroup)?.removeView(it.label)
        }
        panel = null
        if (!enabled) return
        val activity = current.get() ?: return
        if (activity.isFinishing || activity.isDestroyed) return
        runCatching {
            val root = activity.window.decorView as? FrameLayout ?: return
            val view = StatusPanel(activity, status)
            root.addView(view.label, FrameLayout.LayoutParams(-2, -2, Gravity.TOP or Gravity.END).apply {
                marginEnd = view.dp(12)
                topMargin = view.dp(50) + (root.rootWindowInsets?.systemWindowInsetTop ?: 0)
            })
            panel = view
            view.label.post(view)
        }.onFailure { Log.e("诊断面板加载失败", it) }
    }

    companion object {
        fun supports(activity: String): Boolean = when (activity) {
            "com.bilibili.video.videodetail.VideoDetailsActivity",
            "com.bilibili.ship.theseus.detail.UnitedBizDetailsActivity",
            "com.bilibili.video.story.StoryVideoActivity",
            "com.bilibili.video.story.StoryTransparentActivity" -> true
            else -> false
        }
    }
}

internal class StatusPanel(
    activity: Activity,
    private val status: () -> PlaybackStatus,
) : Runnable {
    private val scale = activity.resources.displayMetrics.density
    private var expanded = true
    private var lastWidth = 0
    private var last: PlaybackStatus? = null

    fun dp(n: Int) = (n * scale).roundToInt()

    val label = TextView(activity).apply {
        background = GradientDrawable().apply {
            setColor(0xe5101927.toInt())
            setStroke(dp(1), 0x604ddcca)
            cornerRadius = dp(10).toFloat()
        }
        elevation = dp(24).toFloat()
        setTextSize(TypedValue.COMPLEX_UNIT_DIP, 12f)
        setTextColor(0xfff6faff.toInt())
        setLineSpacing(dp(3).toFloat(), 1f)
        setPadding(dp(12), dp(8), dp(12), dp(8))
        includeFontPadding = false
        setOnClickListener {
            expanded = !expanded
            last = null
            update()
        }
        isFocusable = false
        isFocusableInTouchMode = false
    }

    override fun run() {
        if (!label.isAttachedToWindow) return
        update()
        label.postDelayed(this, if (expanded) 700 else 2000)
    }

    private fun update() {
        runCatching { render() }.onFailure {
            last = null
            label.text = "AI 诊断 · 读取状态异常"
        }
    }

    fun render() {
        val full = expanded
        val data = status()
        val rootWidth = label.rootView.width.takeIf { it > 0 } ?: label.resources.displayMetrics.widthPixels
        if (lastWidth == rootWidth && (last == data || (!full && last?.active == data.active))) return
        val available = (rootWidth - dp(24)).coerceAtLeast(dp(100))
        if (last == null || lastWidth != rootWidth) {
            label.width = minOf(dp(if (full) 314 else 134), available)
        }
        last = data
        lastWidth = rootWidth
        val mint = 0xff75ecd4.toInt()
        val amber = 0xffffce83.toInt()
        val muted = 0xffa8bdd6.toInt()
        val out = SpannableStringBuilder()
        fun part(value: String, color: Int, bold: Boolean = false) {
            val start = out.length
            out.append(value)
            out.setSpan(ForegroundColorSpan(color), start, out.length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
            if (bold) out.setSpan(StyleSpan(Typeface.BOLD), start, out.length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
        }
        part("AI 诊断", mint, true)
        part(if (full) "   手机端 · " else "  ·  ", muted)
        part(if (data.active) "已开启" else "未启用", if (data.active) mint else amber)
        part(if (full) "     点按收起" else "  ＋", muted)
        if (full) {
            part("\n播放   ", muted)
            out.append(data.player).append(" · ").append(data.skip)
            part("\n视频   ", muted)
            out.append(data.video?.let { "${it.bvid} · CID ${it.cid}" } ?: "未取得标识")
            part("\n社区   ", muted)
            out.append(data.community)
            part("\n识别   ", muted)
            part(data.ai, if (data.ai.contains("失败") || data.ai.startsWith("未提交")) amber else mint, true)
        }
        label.text = out
    }
}
