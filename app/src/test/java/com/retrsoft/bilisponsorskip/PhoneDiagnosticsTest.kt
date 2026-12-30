package com.retrsoft.bilisponsorskip

import android.app.Activity
import android.content.Context
import android.os.Looper
import android.view.View
import android.view.ViewGroup
import android.widget.LinearLayout
import android.widget.Switch
import android.widget.TextView
import java.time.Duration
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], manifest = Config.NONE, qualifiers = "w360dp-h800dp-port")
class PhoneDiagnosticsTest {
    private val activity = Robolectric.buildActivity(Activity::class.java).setup().get()
    private val looper = shadowOf(Looper.getMainLooper())
    private val title = TextView(activity).apply {
        id = android.R.id.title
        text = "空降助手 · AI 广告识别"
    }
    private val frame = LinearLayout(activity).apply {
        id = android.R.id.widget_frame
        visibility = View.GONE
    }
    private val row = LinearLayout(activity).apply {
        addView(title, LinearLayout.LayoutParams(0, -2, 1f))
        addView(frame, LinearLayout.LayoutParams(-2, -1))
    }

    @Test fun independentSwitchOnRightPersistsAndDoesNotLeakIntoRecycledRows() {
        activity.setContentView(row, ViewGroup.LayoutParams(-1, -2))
        val prefs = activity.getSharedPreferences("bss_ai", Context.MODE_PRIVATE)
        prefs.edit().putBoolean("personal_enabled", true).putBoolean("enabled", true)
            .putString("url", "https://example.org").putString("token", "a".repeat(64))
            .putString("device_token", "b".repeat(64)).apply()
        val settings = AiSettings(activity)
        val before = settings.config
        assertTrue(before.active)
        val toggles = mutableListOf<Boolean>()
        settings.changed = { fail("不能重置配对和识别任务") }
        settings.diagnosticsChanged = { toggles += it }
        settings.bindDiagnostics(row, true)
        settings.bindDiagnostics(row, true)
        looper.idle()
        val switch = frame.getChildAt(0) as Switch
        assertEquals(1, frame.childCount)
        assertEquals("诊断面板", switch.text.toString())
        assertTrue(switch.isShown)
        assertTrue(frame.left >= title.right && title.width > 0 && switch.width > 0)
        assertFalse(switch.isChecked)
        switch.performClick()
        assertEquals(listOf(true), toggles)
        assertTrue(AiSettings(activity).diagnosticsEnabled)
        assertEquals(before, AiSettings(activity).config)
        assertEquals("b".repeat(64), prefs.getString("device_token", null))
        settings.bindDiagnostics(row, false)
        assertEquals(View.GONE, frame.visibility)
        assertEquals(0, frame.childCount)
        settings.bindDiagnostics(row, true)
        val rebound = frame.getChildAt(0) as Switch
        assertTrue(rebound.isChecked)
        rebound.performClick()
        assertFalse(AiSettings(activity).diagnosticsEnabled)
        assertEquals(listOf(true, false), toggles)
        assertTrue(settings.config.active)
    }

    @Test fun overlayOnlyReadsWhileEnabledAndForeground() {
        assertTrue(DiagnosticOverlay.supports("com.bilibili.ship.theseus.detail.UnitedBizDetailsActivity"))
        assertTrue(DiagnosticOverlay.supports("com.bilibili.video.story.StoryVideoActivity"))
        assertFalse(DiagnosticOverlay.supports("com.bilibili.app.preferences.BiliPreferencesActivity"))
        val root = activity.window.decorView as ViewGroup
        val count = root.childCount
        var reads = 0
        val overlay = DiagnosticOverlay {
            reads++
            PlaybackStatus(true, "进度 12 秒", SkipController.VideoKey("BV1aaaaaaaaa", "123"),
                "无赞助标记", "转录分析中 · 已处理 12%", "自动跳过")
        }
        overlay.onActivityResumed(activity)
        looper.idle()
        assertEquals(count, root.childCount)
        assertEquals(0, reads)
        overlay.enabled = true
        overlay.onActivityResumed(activity)
        looper.idle()
        assertEquals(count + 1, root.childCount)
        val label = root.getChildAt(count) as TextView
        assertTrue(label.text.contains("手机端"))
        assertTrue(label.text.contains("12%"))
        assertTrue(label.text.contains("CID 123"))
        assertFalse(label.isFocusable)
        label.performClick()
        assertFalse(label.text.contains("CID"))
        label.performClick()
        assertTrue(label.text.contains("CID"))
        overlay.enabled = false
        val n = reads
        looper.idleFor(Duration.ofSeconds(3))
        assertEquals(n, reads)
        assertEquals(count, root.childCount)
        overlay.enabled = true
        looper.idle()
        overlay.onActivityPaused(activity)
        val pausedReads = reads
        looper.idleFor(Duration.ofSeconds(2))
        assertEquals(count, root.childCount)
        assertEquals(pausedReads, reads)
    }
}
