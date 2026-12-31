package com.retrsoft.bilisponsorskip

import android.app.Application
import java.net.SocketTimeoutException
import java.util.concurrent.Executor
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], manifest = Config.NONE)
class RouteMetricsTest {
    private val app: Application get() = RuntimeEnvironment.getApplication()
    private val now = System.currentTimeMillis() / 1000

    @Test fun outagesSurviveRestartAndAcknowledgementsOnlyRemoveTheirOwnBatch() {
        val queue = RouteOutbox(app)
        queue.add("Altare", false, now, 12000L, AiConnectTimeout())
        queue.add("ColoCrossing", false, now, 430L, null)
        queue.add("ColoCrossing", true, now, 40000L, SocketTimeoutException("secret"))
        val batch = queue.batch()
        assertEquals(3, batch.length())
        assertEquals("connect_timeout", batch.getJSONObject(0).getString("result"))
        assertFalse(batch.getJSONObject(0).getBoolean("switched"))
        assertTrue(batch.getJSONObject(1).getBoolean("switched"))
        assertFalse(batch.getJSONObject(2).getBoolean("switched"))
        assertEquals("poll", batch.getJSONObject(2).getString("action"))
        assertEquals("read_timeout", batch.getJSONObject(2).getString("result"))
        assertFalse(batch.toString().contains("secret"))
        queue.close()
        val restarted = RouteOutbox(app)
        assertEquals(batch.toString(), restarted.batch().toString())
        restarted.add("RackNerd", true, now, 120, null)
        restarted.ack(batch)
        restarted.ack(batch)
        assertEquals(1, restarted.batch().length())
        assertEquals("RackNerd", restarted.batch().getJSONObject(0).getString("line"))
        restarted.close()
    }

    @Test fun actualAttemptsAndSwitchesIncludeTimeoutBeforeSubmission() {
        val queue = RouteOutbox(app)
        val key = SkipController.VideoKey("BV1aaaaaaaaa", "123")
        val config = AiConfig(true, "https://example.org", "b".repeat(64))
        val feed = AiFeed({}, Executor { it.run() },
            AiRoutes(config.url, "https://backup.example", "https://alt.example"), queue) { route, _, _ ->
            if (route.url.contains("alt.")) throw AiConnectTimeout()
            AiJob("a".repeat(32), true, emptyList(), "ready", 100, false)
        }
        feed.poll(key, config, 0)
        repeat(5) { feed.poll(key, config, 2000) }
        val batch = queue.batch()
        queue.close()
        assertEquals(batch.toString(), 2, batch.length())
        assertEquals("Altare", batch.getJSONObject(0).getString("line"))
        assertEquals("ok", batch.getJSONObject(1).getString("result"))
        assertTrue(batch.getJSONObject(1).getBoolean("switched"))
        assertFalse(batch.toString().contains(key.bvid))
        assertFalse(batch.toString().contains(config.token))
    }
}
