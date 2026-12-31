package com.retrsoft.bilisponsorskip

import android.util.Base64
import org.json.JSONObject
import java.io.EOFException
import java.io.IOException
import java.net.HttpURLConnection
import java.net.SocketException
import java.net.SocketTimeoutException
import java.net.UnknownHostException
import java.net.URI
import java.security.KeyStore
import java.security.cert.CertificateFactory
import java.util.concurrent.Executor
import java.util.concurrent.Executors
import javax.net.ssl.HttpsURLConnection
import javax.net.ssl.SSLContext
import javax.net.ssl.TrustManagerFactory

internal data class AiConfig(
    val enabled: Boolean = false,
    val url: String = "",
    val token: String = "",
) {
    val active: Boolean = enabled && token.matches(Regex("[!-~]{24,256}")) && runCatching {
        val uri = URI(url)
        uri.scheme == "https" && !uri.host.isNullOrBlank() && uri.userInfo == null &&
            uri.query == null && uri.fragment == null && (uri.port == -1 || uri.port in 1..65535)
    }.getOrDefault(false)

    override fun toString() = "AiConfig(active=$active)"
}

internal data class AiJob(
    val id: String,
    val finished: Boolean,
    val segments: List<SponsorBlockClient.Segment>,
    val status: String,
    val progress: Int,
    val community: Boolean,
)

internal fun parseAiJob(raw: String, key: SkipController.VideoKey): AiJob {
    val data = JSONObject(raw)
    require(data.getString("videoId") == key.bvid && data.getString("cid") == key.cid)
    val id = data.getString("jobId")
    require(id.matches(Regex("[a-f0-9]{32}")))
    val status = data.getString("status")
    if (status == "failed") throw TaskFailure(data.optString("error"))
    require(status in setOf("queued", "transcribing", "ready"))
    val duration = data.get("durationMs") as Int
    val processed = data.get("processedMs") as Int
    require(duration > 0 && processed in 0..duration)
    val source = data.optString("source", "ai")
    require(source == "ai" || (source == "community" && status == "ready"))
    val items = data.getJSONArray("segments")
    require(items.length() <= 100)
    if (status == "queued") require(processed == 0 && items.length() == 0)
    if (status == "ready") require(processed == duration)
    val segments = buildList {
        var lastEnd = 0
        for (index in 0 until items.length()) {
            val item = items.getJSONObject(index)
            val start = item.get("startMs") as Int
            val end = item.get("endMs") as Int
            require(item.getString("category") == "sponsor")
            require(start >= lastEnd && end > start && end <= processed && end - start <= 300_000)
            require(start != 0 || end != duration)
            add(SponsorBlockClient.Segment(start, end, "$source:$id:$start:$end", "sponsor", isAi = source == "ai"))
            lastEnd = end
        }
    }
    return AiJob(id, status == "ready", segments, status, (processed * 100L / duration).toInt(), source == "community")
}

internal fun combineSegments(
    community: List<SponsorBlockClient.Segment>,
    ai: List<SponsorBlockClient.Segment>,
): List<SponsorBlockClient.Segment> {
    if (ai.isEmpty()) return community
    val extra = ai.filter { candidate ->
        // 整片标签与重点是独立标记，只有真实的社区区间才参与重叠判断。
        community.none {
            (it.actionType == SponsorBlockClient.ACTION_SKIP || it.actionType == SponsorBlockClient.ACTION_MUTE) &&
                it.startMs < candidate.endMs && candidate.startMs < it.endMs
        }
    }
    return (community + extra).sortedBy { it.startMs }
}

// 仅本模块的专属服务连接信任私有 CA。系统主机名验证保持开启。
private val personalTls by lazy {
    val cert = CertificateFactory.getInstance("X.509").generateCertificate(
        Base64.decode(BuildConfig.AI_CA, Base64.DEFAULT).inputStream(),
    )
    val roots = KeyStore.getInstance(KeyStore.getDefaultType()).apply {
        load(null, null)
        setCertificateEntry("bss", cert)
    }
    val trust = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm()).apply { init(roots) }
    SSLContext.getInstance("TLS").apply { init(null, trust.trustManagers, null) }.socketFactory
}

// 只对个人版内置服务选路。用实际请求更新评分，不额外探测或并行提交。
internal class AiRoutes(
    private val primary: String,
    private val backup: String,
    private val edge: String = "",
) {
    private class Line(val url: String, val initialMs: Double) {
        var averageMs: Double? = null
        var recentFailure = 0.0
        var updated = 0L
        var blockedUntil = 0L

        fun score(now: Long): Double {
            if (now - updated >= 600_000L) return initialMs
            return (averageMs ?: initialMs) + recentFailure * 3000
        }
    }

    private val lines = listOf(Line(edge, 600.0), Line(primary, 1200.0), Line(backup, 1400.0))
        .filter { it.url.isNotEmpty() }

    private var observations = 0

    @Synchronized
    fun select(config: AiConfig, now: Long = System.nanoTime() / 1_000_000): AiConfig {
        if (config.url != primary || lines.size < 2) return config
        val ready = lines.filter { now >= it.blockedUntil }
        // 每 12 次成功请求，借一次正常请求复测最久未用的健康线路，不额外提交。
        if (edge.isNotEmpty() && observations >= 12 && ready.size > 1) {
            observations = 0
            val sample = ready.minBy { it.updated }
            return config.copy(url = sample.url)
        }
        val best = ready.minByOrNull { it.score(now) } ?: lines.minBy { it.blockedUntil }
        return if (best.url == primary) config else config.copy(url = best.url)
    }

    @Synchronized
    fun success(attempt: AiConfig, elapsedMs: Long, now: Long = System.nanoTime() / 1_000_000) {
        val line = lines.find { it.url == attempt.url } ?: return
        if (edge.isEmpty()) return
        observations++
        val sample = elapsedMs.coerceIn(1L, 12_000L).toDouble()
        val prior = line.averageMs
        line.averageMs = if (prior == null || now - line.updated >= 600_000L) sample else prior * 0.65 + sample * 0.35
        line.recentFailure = if (now - line.updated >= 600_000L) 0.0 else line.recentFailure * 0.65
        line.updated = now
        line.blockedUntil = 0
    }

    @Synchronized
    fun failed(attempt: AiConfig, error: Throwable?, now: Long = System.nanoTime() / 1_000_000): Boolean {
        if (lines.size < 2) return false
        if (error !is SocketTimeoutException && error !is SocketException &&
            error !is UnknownHostException && error !is EOFException && error !is RelayUnavailable) return false
        val line = lines.find { it.url == attempt.url } ?: return false
        // 双线路旧配置保留原来的五分钟回切规则。
        if (edge.isNotEmpty()) {
            observations = 0
            if (now - line.updated >= 600_000L) line.averageMs = null
            line.recentFailure = if (now - line.updated >= 600_000L) 0.35 else line.recentFailure * 0.65 + 0.35
            line.updated = now
        }
        line.blockedUntil = now + 300_000L
        return true
    }

    fun label(url: String): String = when (url) {
        edge -> "Altare"
        primary -> "ColoCrossing"
        backup -> "RackNerd"
        else -> ""
    }
}

internal class RelayUnavailable : IOException()

private val pairRoutes = AiRoutes(BuildConfig.AI_URL, BuildConfig.AI_BACKUP_URL)
private val personalRoutes = AiRoutes(BuildConfig.AI_URL, BuildConfig.AI_BACKUP_URL, BuildConfig.AI_EDGE_URL)

private const val AI_CONNECT_TIMEOUT = 12_000

internal fun AiConfig.connect(path: String): HttpsURLConnection {
    require(active)
    val connection = URI(url.trimEnd('/') + path).toURL().openConnection() as HttpsURLConnection
    if (url == BuildConfig.AI_URL || url == BuildConfig.AI_BACKUP_URL) {
        connection.sslSocketFactory = personalTls
    }
    connection.instanceFollowRedirects = false
    connection.useCaches = false
    connection.setRequestProperty("Authorization", "Bearer $token")
    return connection
}

internal fun pairDevice(config: AiConfig): Int {
    require(config.url == BuildConfig.AI_URL && BuildConfig.AI_INVITE.isNotBlank())
    val route = pairRoutes.select(config)
    return try {
        pairOnce(route)
    } catch (e: IOException) {
        if (!pairRoutes.failed(route, e)) throw e
        // 配对复用同一设备令牌。收到明确的 HTTP 拒绝时不换线。
        pairOnce(pairRoutes.select(config))
    }
}

private fun pairOnce(config: AiConfig): Int {
    val connection = config.connect("/v1/pair")
    try {
        connection.requestMethod = "POST"
        connection.connectTimeout = AI_CONNECT_TIMEOUT
        connection.readTimeout = 10_000
        connection.setRequestProperty("X-Enrollment", BuildConfig.AI_INVITE)
        connection.doOutput = true
        connection.setFixedLengthStreamingMode(0)
        connection.outputStream.close()
        return connection.responseCode
    } finally {
        connection.disconnect()
    }
}

internal fun requestAi(config: AiConfig, key: SkipController.VideoKey, job: String?): AiJob {
    val payload = if (job == null) PlaybackInfo.payload(key.bvid, key.cid).toString().toByteArray() else null
    val raw = if (config.url.isNotEmpty() && config.url == BuildConfig.AI_EDGE_URL) {
        config.relay(job, payload)
    } else {
        config.connect("/v1/jobs" + (job?.let { "/$it" } ?: "")).exchangeAi(payload)
    }
    return parseAiJob(raw, key).also { require(job == null || it.id == job) }
}

internal class AiConnectTimeout : SocketTimeoutException()

internal fun HttpURLConnection.exchangeAi(payload: ByteArray?, envelope: Boolean = false): String {
    var connected = false
    try {
        connectTimeout = AI_CONNECT_TIMEOUT
        readTimeout = 40_000
        val media = if (envelope) "application/jose" else "application/json"
        setRequestProperty("Accept", media)
        if (payload != null) {
            requestMethod = "POST"
            doOutput = true
            setRequestProperty("Content-Type", media)
            setFixedLengthStreamingMode(payload.size)
        }
        // 在写入请求前显式建立 HTTPS 连接，握手阶段超时也归为连接超时。
        connect()
        connected = true
        if (payload != null) outputStream.use { it.write(payload) }
        val code = responseCode
        if (code != 200) throw HttpFailure(code)
        return inputStream.bufferedReader().use { reader ->
            val buf = CharArray(4096)
            buildString {
                while (true) {
                    val n = reader.read(buf)
                    if (n < 0) break
                    require(length + n <= (if (envelope) 128 else 64) * 1024)
                    append(buf, 0, n)
                }
            }
        }
    } catch (error: IOException) {
        val timeout = generateSequence<Throwable>(error) { it.cause }
            .take(6).filterIsInstance<SocketTimeoutException>().firstOrNull() ?: throw error
        if (!connected) throw AiConnectTimeout()
        throw timeout
    } finally {
        disconnect()
    }
}

// 只在收到播放进度时发起查询。每次切换视频或更改配置，旧会话的回执立即失效。
internal class AiFeed(
    private val onChanged: () -> Unit,
    private val executor: Executor = Executors.newSingleThreadExecutor { task ->
        Thread(task, "BiliSponsorSkip-ai").apply { isDaemon = true }
    },
    private val routes: AiRoutes = personalRoutes,
    private val outbox: RouteOutbox? = null,
    private val request: (AiConfig, SkipController.VideoKey, String?) -> AiJob = ::requestAi,
) {
    private class Session(val key: SkipController.VideoKey, val config: AiConfig) {
        var job: AiJob? = null
        var nextAt = 0L
        var failures = 0
        var retrying: String? = null
        var diagnostic = "等待提交"
    }

    private var current: Session? = null
    @Volatile
    var lineName = ""
        private set
    val usingBackup: Boolean get() = lineName == "RackNerd" || lineName == "Altare"

    @Synchronized
    fun clear() {
        current = null
        lineName = ""
    }

    @Synchronized
    fun diagnostic(key: SkipController.VideoKey): String? = current?.takeIf { it.key == key }?.diagnostic

    @Synchronized
    fun segments(key: SkipController.VideoKey): List<SponsorBlockClient.Segment> =
        current?.takeIf { it.key == key }?.job?.segments.orEmpty()

    @Synchronized
    fun poll(key: SkipController.VideoKey, config: AiConfig, now: Long) {
        if (!config.active) {
            clear()
            return
        }
        val session = current?.takeIf { it.key == key && it.config == config }
            ?: Session(key, config).also {
                current = it
                lineName = ""
            }
        if (session.job?.finished == true || now < session.nextAt) return
        val queuedAt = System.nanoTime()
        session.nextAt = Long.MAX_VALUE
        val job = session.job
        val action = if (job == null) "提交" else "查询"
        session.diagnostic = session.retrying ?: job?.summary() ?: "等待提交"
        executor.execute {
            val route = routes.select(config)
            synchronized(this) {
                if (current !== session) return@execute
                lineName = routes.label(route.url)
                session.diagnostic = session.retrying ?: if (job == null) "正在提交" else "查询中 · ${job.summary()}"
            }
            val at = System.currentTimeMillis() / 1000
            val started = System.nanoTime()
            val result = runCatching { request(route, key, job?.id) }
            val finished = System.nanoTime()
            val elapsedMs = (finished - started) / 1_000_000
            // 已经发出的请求即使切换视频也要记录，统计故障不能干扰播放。
            runCatching {
                outbox?.add(routes.label(route.url), job != null, at, elapsedMs, result.exceptionOrNull())
            }.onFailure { Log.d("线路统计写入失败 · ${it.javaClass.simpleName}") }
            val changed = synchronized(this) {
                if (current !== session) return@execute
                val previous = session.job?.segments.orEmpty()
                val finishedAt = now + (finished - queuedAt) / 1_000_000
                val received = result.getOrNull()
                if (received == null) {
                    // 保留任务号和已收到的片段。只有首次提交没有拿到任务号时才按同一视频和分 P 重发。
                    val error = result.exceptionOrNull()
                    val fastRetry = routes.failed(route, error) || error is SocketTimeoutException
                    val delaySeconds = when (++session.failures) {
                        1 -> if (fastRetry) 1 else 10
                        2 -> if (fastRetry) 10 else 60
                        else -> 0
                    }
                    session.nextAt = if (delaySeconds == 0) Long.MAX_VALUE else finishedAt + delaySeconds * 1000L
                    val reason = failureLabel(error)
                    session.retrying = if (fastRetry && delaySeconds > 0) "$action 失败 · $reason，重试中" else null
                    val retry = if (delaySeconds == 0) "重试结束" else "${delaySeconds} 秒后重试"
                    session.diagnostic = "$action 失败 · $reason · $retry"
                } else {
                    routes.success(route, elapsedMs)
                    session.failures = 0
                    session.retrying = null
                    session.job = received
                    session.diagnostic = received.summary()
                    session.nextAt = finishedAt + 3_000L
                }
                session.job?.segments.orEmpty() != previous
            }
            result.exceptionOrNull()?.let { Log.e("AI 片段查询失败：${it.javaClass.simpleName}") }
            if (changed) onChanged()
        }
    }
}
