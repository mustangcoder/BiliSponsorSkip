package com.retrsoft.bilisponsorskip

import android.util.Base64
import org.json.JSONObject
import java.net.URI
import java.security.KeyStore
import java.security.cert.CertificateFactory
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

private fun AiConfig.connect(path: String): HttpsURLConnection {
    require(active)
    val connection = URI(url.trimEnd('/') + path).toURL().openConnection() as HttpsURLConnection
    if (url == BuildConfig.AI_URL) connection.sslSocketFactory = personalTls
    connection.instanceFollowRedirects = false
    connection.useCaches = false
    connection.connectTimeout = 7_000
    connection.readTimeout = 40_000
    connection.setRequestProperty("Authorization", "Bearer $token")
    return connection
}

internal fun pairDevice(config: AiConfig): Int {
    require(config.url == BuildConfig.AI_URL && BuildConfig.AI_INVITE.isNotBlank())
    val connection = config.connect("/v1/pair")
    try {
        connection.requestMethod = "POST"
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
    val connection = config.connect("/v1/jobs" + (job?.let { "/$it" } ?: ""))
    try {
        connection.setRequestProperty("Accept", "application/json")
        if (job == null) {
            connection.requestMethod = "POST"
            connection.doOutput = true
            connection.setRequestProperty("Content-Type", "application/json")
            val payload = PlaybackInfo.payload(key.bvid, key.cid)
            connection.outputStream.use { it.write(payload.toString().toByteArray()) }
        }
        val code = connection.responseCode
        if (code != 200) throw HttpFailure(code)
        val raw = connection.inputStream.bufferedReader().use { reader ->
            val buf = CharArray(4096)
            buildString {
                while (true) {
                    val n = reader.read(buf)
                    if (n < 0) break
                    require(length + n <= 64 * 1024)
                    append(buf, 0, n)
                }
            }
        }
        return parseAiJob(raw, key).also { require(job == null || it.id == job) }
    } finally {
        connection.disconnect()
    }
}

// 只在收到播放进度时发起查询。每次切换视频或更改配置，旧会话的回执立即失效。
internal class AiFeed(private val onChanged: () -> Unit) {
    private class Session(val key: SkipController.VideoKey, val config: AiConfig) {
        var job: AiJob? = null
        var nextAt = 0L
        var failures = 0
        var diagnostic = "等待提交"
    }

    private var current: Session? = null
    private val executor = Executors.newSingleThreadExecutor { task ->
        Thread(task, "BiliSponsorSkip-ai").apply { isDaemon = true }
    }

    @Synchronized
    fun clear() {
        current = null
    }

    @Synchronized
    fun diagnostic(key: SkipController.VideoKey): String? = current?.takeIf { it.key == key }?.diagnostic

    @Synchronized
    fun segments(key: SkipController.VideoKey): List<SponsorBlockClient.Segment> =
        current?.takeIf { it.key == key }?.job?.segments.orEmpty()

    @Synchronized
    fun poll(key: SkipController.VideoKey, config: AiConfig, now: Long) {
        if (!config.active) return
        val session = current?.takeIf { it.key == key && it.config == config }
            ?: Session(key, config).also { current = it }
        if (session.job?.finished == true || now < session.nextAt) return
        session.nextAt = Long.MAX_VALUE
        val job = session.job
        val action = if (job == null) "提交" else "查询"
        session.diagnostic = if (job == null) "等待提交" else job.summary()
        executor.execute {
            synchronized(this) {
                if (current !== session) return@execute
                session.diagnostic = if (job == null) "正在提交" else "查询中 · ${job.summary()}"
            }
            val result = runCatching { requestAi(config, key, job?.id) }
            val changed = synchronized(this) {
                if (current !== session) return@execute
                val previous = session.job?.segments.orEmpty()
                val received = result.getOrNull()
                if (received == null) {
                    session.failures++
                    session.nextAt = when (session.failures) {
                        1 -> System.currentTimeMillis() + 10_000L
                        2 -> System.currentTimeMillis() + 60_000L
                        else -> Long.MAX_VALUE
                    }
                    val retry = when (session.failures) {
                        1 -> "10 秒后重试"
                        2 -> "60 秒后重试"
                        else -> "重试结束"
                    }
                    session.diagnostic = "$action 失败 · ${failureLabel(result.exceptionOrNull())} · $retry"
                    session.job = null
                } else {
                    session.failures = 0
                    session.job = received
                    session.diagnostic = received.summary()
                    session.nextAt = System.currentTimeMillis() + 3_000L
                }
                session.job?.segments.orEmpty() != previous
            }
            result.exceptionOrNull()?.let { Log.e("AI 片段查询失败：${it.javaClass.simpleName}") }
            if (changed) onChanged()
        }
    }
}
