package com.retrsoft.bilisponsorskip

import android.app.Activity
import android.graphics.drawable.GradientDrawable
import android.os.SystemClock
import android.text.SpannableStringBuilder
import android.text.Spanned
import android.text.TextUtils
import android.text.style.ForegroundColorSpan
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
                marginEnd = view.dp(8)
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
    private var detailsUntil = 0L
    private var lastWidth = 0
    private var last: PlaybackStatus? = null

    fun dp(n: Int) = (n * scale).roundToInt()

    val label = TextView(activity).apply {
        background = GradientDrawable().apply {
            setColor(0xb8141a22.toInt())
            cornerRadius = dp(8).toFloat()
        }
        elevation = dp(4).toFloat()
        setTextSize(TypedValue.COMPLEX_UNIT_DIP, 12f)
        setTextColor(0xfff6faff.toInt())
        includeFontPadding = false
        ellipsize = TextUtils.TruncateAt.END
        setOnClickListener {
            detailsUntil = if (detailsUntil == 0L) SystemClock.uptimeMillis() + 8_000 else 0L
            update()
        }
        isFocusable = false
        isFocusableInTouchMode = false
    }

    override fun run() {
        if (!label.isAttachedToWindow) return
        update()
        label.postDelayed(this, 1000)
    }

    private fun update() {
        runCatching { render() }.onFailure {
            last = null
            label.text = "AI · 状态异常"
        }
    }

    fun render() {
        val data = status()
        if (data.video != last?.video || SystemClock.uptimeMillis() >= detailsUntil) detailsUntil = 0L
        val full = detailsUntil != 0L
        val width = label.rootView.width.takeIf { it > 0 } ?: label.resources.displayMetrics.widthPixels
        val changed = lastWidth != width || full != (label.maxLines > 1) || last == null
        if (!changed && last == data) return
        if (changed) {
            label.maxLines = if (full) 6 else 1
            label.maxWidth = if (full) {
                minOf(dp(284), (width - dp(24)).coerceAtLeast(1))
            } else {
                minOf(dp(184), width / 2)
            }
            val horizontal = dp(if (full) 10 else 7)
            val vertical = dp(if (full) 7 else 4)
            label.setPadding(horizontal, vertical, horizontal, vertical)
            label.setLineSpacing(if (full) dp(2).toFloat() else 0f, 1f)
        }
        lastWidth = width
        last = data
        val brief = data.brief()
        val accent = when {
            !data.active || "失败" in data.ai || "失败" in data.skip -> 0xffffce83.toInt()
            brief.startsWith("社区") -> 0xffa9d4ff.toInt()
            else -> 0xff91f5d9.toInt()
        }
        if (!full && !changed && label.text.toString() == brief && label.currentTextColor == accent) return
        if (full) {
            val out = SpannableStringBuilder("AI · ").append(data.ai)
            out.setSpan(ForegroundColorSpan(accent), 0, out.length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
            if (data.line.isNotEmpty()) out.append("\n线路 · ").append(data.line)
            out.append("\n").append(data.player).append(" · ").append(data.skip)
            out.append("\n社区 · ").append(data.community)
            data.video?.let { out.append("\n${it.bvid} · CID ${it.cid}") }
            label.setTextColor(0xfff6faff.toInt())
            label.text = out
        } else {
            label.setTextColor(accent)
            label.text = brief
        }
    }
}
