package com.retrsoft.bilisponsorskip

import android.app.Activity
import android.app.Application
import android.os.Looper
import android.view.View
import android.widget.FrameLayout
import java.lang.reflect.Method
import java.time.Duration
import java.util.concurrent.CountDownLatch
import java.util.concurrent.ExecutorService
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], manifest = Config.NONE)
class PlaybackLifecycleTest {
    private class Player {
        var reads = 0
        var durationReads = 0
        fun position(): Int { reads++; return -1 }
        fun total(): Int { durationReads++; return 60000 }
        fun seek(@Suppress("UNUSED_PARAMETER") position: Int) = Unit
    }

    private val app = RuntimeEnvironment.getApplication() as Application
    private val activity = Robolectric.buildActivity(Activity::class.java).setup().get()
    private val settings = SettingsRepository(app, null)
    private val stats = LocalSkipStatsStore(app)
    private val controller = SkipController(
        app, settings, localStatsStore = stats,
        responseCache = SegmentResponseCache.open(app, settings.current.serverUrl, settings.current.cacheEpoch),
    )
    private val main = shadowOf(Looper.getMainLooper())

    // 直接准备已命中缓存的播放状态，避免调用外部社区接口。
    @Suppress("UNCHECKED_CAST")
    private fun prepareVideo() {
        val field = SkipController::class.java.getDeclaredField("activeVideo").apply { isAccessible = true }
        val key = SkipController.VideoKey("BV1aaaaaaaaa", "123")
        (field.get(controller) as AtomicReference<SkipController.VideoKey?>).set(key)
        val store = SkipController::class.java.getDeclaredMethod(
            "storeSegments", SkipController.VideoKey::class.java, List::class.java,
        ).apply { isAccessible = true }
        store.invoke(controller, key, listOf(SponsorBlockClient.Segment(1000, 2000, "1", "sponsor")))
    }

    @Test fun pollsOnlyDuringForegroundPlaybackAndResumesOnce() {
        val hook = PlayerHook(
            app.classLoader, controller, DexKitScanner("test") {},
            DexMethodCache(app.cacheDir.resolve("methods"), "host", "v"),
        )
        val bind = PlayerHook::class.java.getDeclaredMethod(
            "bindAndPoll", Any::class.java, Method::class.java, Method::class.java, Method::class.java,
        ).apply { isAccessible = true }
        val player = Player()
        controller.addUiStateListener(hook::refreshPolling)
        hook.onActivityResumed(activity)
        bind.invoke(
            hook, player, Player::class.java.getMethod("seek", Int::class.javaPrimitiveType),
            Player::class.java.getMethod("position"), Player::class.java.getMethod("total"),
        )
        main.idleFor(Duration.ofSeconds(5))
        assertEquals(0, player.reads)
        prepareVideo()
        repeat(10) { hook.onActivityResumed(activity) }
        main.idleFor(Duration.ofSeconds(5))
        assertTrue(player.reads in 10..11)
        assertEquals(1, player.durationReads)
        val paused = player.reads
        hook.onActivityPaused(activity)
        main.idleFor(Duration.ofSeconds(5))
        assertEquals(paused, player.reads)
        hook.onActivityResumed(activity)
        main.idleFor(Duration.ofSeconds(1))
        assertTrue(player.reads > paused)
        controller.clearVideo("test")
        val stopped = player.reads
        main.idleFor(Duration.ofSeconds(5))
        assertEquals(stopped, player.reads)
    }

    @Test fun slowStatisticsNeverBlockPlaybackOrDropUpdates() {
        val record = SkipController::class.java.getDeclaredMethod(
            "recordLocalSkip", Int::class.javaPrimitiveType,
        ).apply { isAccessible = true }
        val field = SkipController::class.java.getDeclaredField("statsExecutor").apply { isAccessible = true }
        val executor = field.get(controller) as ExecutorService
        val gate = CountDownLatch(1)
        try {
            executor.execute { gate.await(5, TimeUnit.SECONDS) }
            repeat(25) { record.invoke(controller, 1000) }
            assertNull(stats.currentSnapshot())
            gate.countDown()
            executor.submit {}.get(5, TimeUnit.SECONDS)
            assertEquals(25L, stats.currentSnapshot()!!.count)
            assertEquals(25000L, stats.currentSnapshot()!!.savedMs)
        } finally {
            gate.countDown()
            executor.shutdownNow()
        }
    }

    @Test fun limitsTreeWalksAndDetachesOnPause() {
        val view = object : FrameLayout(activity) {
            var visits = 0
            override fun getChildAt(index: Int): View? {
                visits++
                return super.getChildAt(index)
            }
        }
        view.addView(View(activity))
        activity.setContentView(view)
        prepareVideo()
        val ui = PlayerUiInjector(app, controller)
        ui.onActivityResumed(activity)
        main.idle()
        val decor = activity.window.decorView
        view.visits = 0
        repeat(100) {
            decor.viewTreeObserver.dispatchOnGlobalLayout()
            main.idleFor(Duration.ofMillis(20))
        }
        assertTrue(view.visits in 1..6)
        ui.onActivityPaused(activity)
        main.idle()
        val paused = view.visits
        repeat(50) {
            decor.viewTreeObserver.dispatchOnGlobalLayout()
            main.idleFor(Duration.ofMillis(20))
        }
        assertEquals(paused, view.visits)
    }
}
