package com.retrsoft.bilisponsorskip

import android.app.Activity
import android.content.Context
import android.os.Looper
import android.view.ViewGroup
import android.widget.TextView
import androidx.preference.Preference
import androidx.preference.PreferenceManager
import androidx.preference.SwitchPreferenceCompat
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

    private fun toggle(settings: AiSettings) = diagnosticPreference(
        activity, SwitchPreferenceCompat::class.java.classLoader!!, settings,
    ) as SwitchPreferenceCompat

    @Test fun separateRowPersistsWithoutChangingAiOrPairing() {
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
        val screen = PreferenceManager(activity).createPreferenceScreen(activity)
        val ai = Preference(activity).apply { title = "空降助手 · AI 广告识别"; order = 1 }
        val panel = toggle(settings)
        screen.addPreference(panel)
        screen.addPreference(ai)
        assertSame(ai, screen.getPreference(0))
        assertSame(panel, screen.getPreference(1))
        assertEquals("空降助手 · 诊断面板", panel.title)
        assertFalse(panel.isPersistent)
        assertFalse(panel.isChecked)
        panel.performClick()
        assertTrue(panel.isChecked)
        assertEquals(listOf(true), toggles)
        assertTrue(AiSettings(activity).diagnosticsEnabled)
        assertEquals(before, AiSettings(activity).config)
        assertEquals("b".repeat(64), prefs.getString("device_token", null))
        screen.removePreference(panel)
        val rebound = toggle(AiSettings(activity))
        screen.addPreference(rebound)
        assertTrue(rebound.isChecked)
        rebound.performClick()
        assertFalse(AiSettings(activity).diagnosticsEnabled)
        assertTrue(AiSettings(activity).config.active)
    }

    @Test fun existingPreferenceSurvivesUpgradeAndDoesNotEnableAi() {
        activity.getSharedPreferences("bss_ai", Context.MODE_PRIVATE).edit()
            .putBoolean("show_diagnostics", true).apply()
        val settings = AiSettings(activity)
        val panel = toggle(settings)
        assertTrue(panel.isChecked)
        assertFalse(settings.config.active)
        assertTrue(panel.callChangeListener(false))
        assertFalse(AiSettings(activity).diagnosticsEnabled)
        assertFalse(AiSettings(activity).config.active)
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
        assertEquals(1, label.maxLines)
        assertTrue(label.text.contains("12%"))
        assertFalse(label.text.contains("CID"))
        assertFalse(label.isFocusable)
        label.performClick()
        assertTrue(label.text.contains("CID 123"))
        label.performClick()
        assertFalse(label.text.contains("CID"))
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

    @Test fun compactProgressFailureAndTimedDetails() {
        val activity = Robolectric.buildActivity(Activity::class.java).setup().get()
        val root = activity.window.decorView as ViewGroup
        val looper = shadowOf(Looper.getMainLooper())
        var data = PlaybackStatus(true, "播放中", SkipController.VideoKey("BV1aaaaaaaaa", "123"),
            "无赞助标记", "查询中 · 转录分析中 · 已处理 12% · 0 段", "自动跳过")
        val panel = StatusPanel(activity) { data }
        val label = panel.label
        root.addView(label, ViewGroup.LayoutParams(-2, -2))
        label.post(panel)
        looper.idle()
        assertEquals("AI · 分析 12%", label.text.toString())
        assertEquals(1, label.maxLines)
        assertTrue(label.maxWidth <= root.resources.displayMetrics.widthPixels * 0.55)
        data = data.copy(ai = "转录分析中 · 已处理 53% · 1 段")
        looper.idleFor(java.time.Duration.ofSeconds(2))
        assertTrue(label.text.contains("53%"))
        assertTrue(label.text.contains("1 段"))
        data = data.copy(ai = "查询 失败 · HTTP 503 服务暂不可用 · 10 秒后重试")
        panel.render()
        assertTrue(label.text.contains("HTTP 503"))
        assertFalse(label.text.contains("重试"))
        label.performClick()
        assertTrue(label.text.contains("10 秒后重试"))
        assertTrue(label.text.contains("CID 123"))
        looper.idleFor(java.time.Duration.ofSeconds(9))
        assertEquals(1, label.maxLines)
        assertFalse(label.text.contains("CID"))
        data = data.copy(ai = "服务端返回社区标记 · 2 段")
        panel.render()
        assertEquals("社区 · 2 段", label.text.toString())
        label.performClick()
        data = data.copy(video = SkipController.VideoKey("BV1bbbbbbbbb", "456"), ai = "分析完成 · 未检出广告")
        panel.render()
        assertEquals("AI · 未检出广告", label.text.toString())
        data = data.copy(ai = "分析完成 · 广告 3 段")
        panel.render()
        assertEquals("AI · 广告 3 段", label.text.toString())
        label.removeCallbacks(panel)
    }
}
