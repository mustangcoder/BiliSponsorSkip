package com.retrsoft.bilisponsorskip

import java.io.ByteArrayOutputStream
import java.net.HttpURLConnection
import java.net.SocketTimeoutException
import java.net.URL
import java.util.concurrent.Executor
import javax.net.ssl.SSLException
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], manifest = Config.NONE)
class AiRetryTest {
    private val key = SkipController.VideoKey("BV1aaaaaaaaa", "123")
    private val config = AiConfig(true, "https://example.org", "a".repeat(64))
    private val id = "1".repeat(32)
    private val tasks = ArrayDeque<Runnable>()
    private val executor = Executor { tasks.add(it) }

    private class SlowConnection(val handshake: Boolean) : HttpURLConnection(URL("https://example.org")) {
        val body = ByteArrayOutputStream()
        override fun usingProxy() = false
        override fun disconnect() = Unit
        override fun connect() {
            if (handshake) throw SSLException(SocketTimeoutException("保密信息"))
        }
        override fun getOutputStream() = body
        override fun getResponseCode(): Int = throw SocketTimeoutException("保密信息")
    }

    @Test fun timeoutStageIsBasedOnConnectionProgress() {
        for (handshake in listOf(true, false)) {
            val connection = SlowConnection(handshake)
            val error = runCatching { connection.exchangeAi(byteArrayOf(1)) }.exceptionOrNull()
            assertEquals(12_000, connection.connectTimeout)
            assertEquals(40_000, connection.readTimeout)
            assertEquals(if (handshake) 0 else 1, connection.body.size())
            val label = if (handshake) "连接超时" else "读取超时"
            assertEquals(label, failureLabel(error))
            val state = PlaybackStatus(true, "", key, "", "提交 失败 · $label · 1 秒后重试", "")
            assertEquals("AI · $label", state.brief())
        }
    }

    @Test fun retryOnceQuicklyThenPollOnlyTheExistingJob() {
        val calls = mutableListOf<String?>()
        val feed = AiFeed({}, executor) { _, video, job ->
            assertEquals(key, video)
            calls += job
            when (calls.size) {
                1 -> throw AiConnectTimeout()
                2 -> AiJob(id, false, emptyList(), "queued", 0, false)
                3 -> throw SocketTimeoutException()
                else -> AiJob(id, true, emptyList(), "ready", 100, false)
            }
        }
        fun poll(ms: Long) { feed.poll(key, config, ms) }
        repeat(10) { poll(0) }
        assertEquals(1, tasks.size)
        tasks.removeFirst().run()
        assertTrue(feed.diagnostic(key)!!.contains("连接超时 · 1 秒后重试"))
        poll(900)
        assertTrue(tasks.isEmpty())
        repeat(10) { poll(1500) }
        assertTrue(feed.diagnostic(key)!!.contains("连接超时，重试中"))
        tasks.removeFirst().run()
        poll(5000)
        tasks.removeFirst().run()
        assertTrue(feed.diagnostic(key)!!.contains("读取超时 · 1 秒后重试"))
        poll(5900)
        assertTrue(tasks.isEmpty())
        poll(6500)
        assertTrue(feed.diagnostic(key)!!.contains("读取超时，重试中"))
        tasks.removeFirst().run()
        poll(100000)
        assertTrue(tasks.isEmpty())
        assertEquals(listOf(null, null, id, id), calls)
    }

    @Test fun timeoutsStopAndSwitchingVideoCancelsQueuedRetry() {
        var calls = 0
        val feed = AiFeed({}, executor) { _, _, _ ->
            calls++
            throw SocketTimeoutException()
        }
        for (ms in listOf(0L, 1500L, 3000L, 12000L, 99000L)) {
            feed.poll(key, config, ms)
            if (tasks.isNotEmpty()) tasks.removeFirst().run()
        }
        assertEquals(3, calls)
        assertTrue(feed.diagnostic(key)!!.contains("重试结束"))
        feed.clear()
        feed.poll(key, config, 100000)
        tasks.removeFirst().run()
        feed.poll(key, config, 101500)
        feed.clear()
        tasks.removeFirst().run()
        assertEquals(4, calls)
    }

    @Test fun otherFailuresDoNotFastRetry() {
        val feed = AiFeed({}, executor) { _, _, _ -> throw HttpFailure(403) }
        feed.poll(key, config, 0)
        tasks.removeFirst().run()
        feed.poll(key, config, 1500)
        assertTrue(tasks.isEmpty())
        assertTrue(feed.diagnostic(key)!!.contains("HTTP 403"))
    }

    @Test fun fallbackOnlyUsesTheConfiguredRouteForNetworkErrors() {
        val routes = AiRoutes(config.url, "https://backup.example")
        val custom = config.copy(url = "https://custom.example")
        for (e in listOf(HttpFailure(403), HttpFailure(429), TaskFailure("analysis_failed"),
            SSLException("证书错误"), IllegalArgumentException())) {
            assertFalse(routes.failed(config, e, 0))
        }
        assertFalse(AiRoutes(config.url, "").failed(config, AiConnectTimeout(), 1))
        assertFalse(routes.failed(custom, AiConnectTimeout(), 1))
        assertEquals(config, routes.select(config, 100))
        assertTrue(routes.failed(config, AiConnectTimeout(), 101))
        assertEquals(custom, routes.select(custom, 102))
        val backup = routes.select(config, 300100)
        assertEquals("https://backup.example", backup.url)
        assertEquals(config.token, backup.token)
        assertEquals(config, routes.select(config, 300101))
        assertTrue(routes.failed(config, SocketTimeoutException(), 300102))
        assertTrue(routes.failed(backup, java.net.ConnectException(), 300103))
        assertEquals(config, routes.select(config, 300104))
    }

    @Test fun timeoutOnPollMovesOnlyTheExistingJobToBackup() {
        val routes = AiRoutes(config.url, "https://backup.example")
        val calls = mutableListOf<Pair<String, String?>>()
        val feed = AiFeed({}, executor, routes) { actual, video, job ->
            assertEquals(key, video)
            calls += actual.url to job
            when (calls.size) {
                1 -> AiJob(id, false, emptyList(), "queued", 0, false)
                2 -> throw SocketTimeoutException()
                else -> AiJob(id, true, emptyList(), "ready", 100, false)
            }
        }
        for (ms in listOf(0L, 3500L, 5000L)) {
            repeat(10) { feed.poll(key, config, ms) }
            assertEquals(1, tasks.size)
            tasks.removeFirst().run()
        }
        assertEquals(listOf(config.url to null, config.url to id, "https://backup.example" to id), calls)
        assertTrue(feed.usingBackup)
        val state = PlaybackStatus(true, "", key, "", "分析完成 · 未检出广告", "", backup = feed.usingBackup)
        assertEquals("AI 备 · 未检出广告", state.brief())
        feed.clear()
        assertFalse(feed.usingBackup)
    }

    @Test fun lostSubmissionResponseRetriesSamePartOnBackupAndReturnsToPrimary() {
        val routes = AiRoutes(config.url, "https://backup.example")
        val calls = mutableListOf<String>()
        val feed = AiFeed({}, executor, routes) { actual, video, job ->
            assertNull(job)
            assertEquals(key, video)
            assertEquals(config.token, actual.token)
            calls += actual.url
            if (calls.size < 3) throw java.net.ConnectException()
            AiJob(id, true, emptyList(), "ready", 100, false)
        }
        for (ms in listOf(0L, 1500L, 12000L)) {
            repeat(4) { feed.poll(key, config, ms) }
            tasks.removeFirst().run()
        }
        assertEquals(listOf(config.url, "https://backup.example", config.url), calls)
        assertFalse(feed.usingBackup)
    }

    private val edge = "https://alt.example"
    private val rack = "https://backup.example"

    @Test fun threeRoutesPreferFastReliableEntriesAndIsolateCustomServices() {
        val routes = AiRoutes(config.url, rack, edge)
        val custom = config.copy(url = "https://custom.example")
        assertEquals(custom, routes.select(custom, 0))
        assertEquals(edge, routes.select(config, 0).url)
        val alt = config.copy(url = edge)
        routes.success(alt, 2200, 5)
        assertEquals(config, routes.select(config, 6))
        routes.success(config, 1850, 7)
        assertEquals(rack, routes.select(config, 8).url)
        routes.success(config.copy(url = rack), 410, 9)
        assertEquals(rack, routes.select(config, 10).url)
        assertTrue(routes.failed(config.copy(url = rack), SocketTimeoutException(), 11))
        assertEquals(config.url, routes.select(config, 12).url)
        assertTrue(routes.failed(config, java.net.ConnectException(), 13))
        assertEquals(edge, routes.select(config, 14).url)
        assertEquals(edge, routes.select(config, 900000).url)
        assertFalse(routes.failed(custom, SocketTimeoutException(), 900001))
        assertFalse(routes.failed(alt, HttpFailure(403), 900002))
        assertTrue(routes.failed(alt, RelayUnavailable(), 900003))
        assertEquals(config.url, routes.select(config, 900004).url)
    }

    @Test fun gatewayFailureAndLostPollDoNotCreateAnotherTask() {
        val routes = AiRoutes(config.url, rack, edge)
        val calls = mutableListOf<Pair<String, String?>>()
        val feed = AiFeed({}, executor, routes) { actual, video, job ->
            assertEquals(key, video)
            calls += actual.url to job
            when (calls.size) {
                1 -> AiJob(id, false, emptyList(), "queued", 0, false)
                2 -> throw RelayUnavailable()
                3 -> throw AiConnectTimeout()
                else -> AiJob(id, true, emptyList(), "ready", 100, false)
            }
        }
        for (ms in listOf(0L, 3500L, 5000L, 16000L)) {
            repeat(12) { feed.poll(key, config, ms) }
            assertEquals(1, tasks.size)
            tasks.removeFirst().run()
        }
        feed.poll(key, config, 90000)
        assertTrue(tasks.isEmpty())
        assertEquals(listOf(edge to null, edge to id, config.url to id, rack to id), calls)
    }

    @Test fun noConcurrentSubmissionsWhenEveryRouteFails() {
        val calls = mutableListOf<String>()
        val feed = AiFeed({}, executor, AiRoutes(config.url, rack, edge)) { actual, video, job ->
            assertNull(job)
            assertEquals(key, video)
            calls += actual.url
            throw AiConnectTimeout()
        }
        for (ms in listOf(0L, 1500L, 12000L, 89000L)) {
            repeat(20) { feed.poll(key, config, ms) }
            if (tasks.isNotEmpty()) tasks.removeFirst().run()
        }
        assertTrue(tasks.isEmpty())
        assertEquals(listOf(edge, config.url, rack), calls)
    }

    @Test fun realTrafficSamplesUnusedLinesAndLearnsTheirLatency() {
        val routes = AiRoutes(config.url, rack, edge)
        repeat(12) {
            val selected = routes.select(config, it.toLong())
            assertEquals(edge, selected.url)
            routes.success(selected, 490, it + 1L)
        }
        val sample = routes.select(config, 13)
        assertEquals(config.url, sample.url)
        routes.success(sample, 210, 14)
        assertEquals(config.url, routes.select(config, 15).url)
        assertTrue(routes.failed(sample, AiConnectTimeout(), 16))
        assertEquals(edge, routes.select(config, 17).url)
    }
}
