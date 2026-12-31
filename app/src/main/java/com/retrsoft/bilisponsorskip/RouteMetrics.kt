package com.retrsoft.bilisponsorskip

import android.content.Context
import android.database.sqlite.SQLiteDatabase
import java.io.File
import java.io.IOException
import java.net.SocketTimeoutException
import java.util.UUID
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import javax.net.ssl.SSLException
import org.json.JSONArray
import org.json.JSONObject

// 仅在 AI 工作线程记录，上传走独立线程。统计不参与线路评分，不触发任务和轮询。
internal class RouteOutbox(
    context: Context,
    private val config: (() -> AiConfig)? = null,
) : java.io.Closeable {
    private val app = context.applicationContext
    private val db by lazy {
        SQLiteDatabase.openOrCreateDatabase(File(app.noBackupFilesDir, "bss-route-v1.db"), null).apply {
            execSQL("CREATE TABLE IF NOT EXISTS pending(id TEXT PRIMARY KEY, atSec INTEGER, event TEXT)")
        }
    }
    override fun close() {
        uploader.shutdownNow()
        db.close()
    }

    private var previous: String? = null
    private val uploader = Executors.newSingleThreadScheduledExecutor { task ->
        Thread(task, "BSS-route-report").apply { isDaemon = true }
    }
    private var scheduled = false
    private var failures = 0
    private var lastCleanup = 0L
    @Volatile private var preferred = ""

    init {
        if (config != null) schedule(4)
    }

    fun add(line: String, poll: Boolean, at: Long, elapsed: Long, error: Throwable?) {
        if (line.isEmpty()) return
        val result = when (error) {
            null -> "ok"
            is AiConnectTimeout -> "connect_timeout"
            is SocketTimeoutException -> "read_timeout"
            is SSLException -> "tls"
            is HttpFailure -> "http"
            is RelayUnavailable -> "relay"
            is TaskFailure -> "task"
            is IOException -> "connect"
            else -> "invalid"
        }
        val id = UUID.randomUUID().toString().replace("-", "")
        val row = JSONObject().put("id", id).put("at", at).put("line", line)
            .put("action", if (poll) "poll" else "submit").put("result", result)
            .put("elapsed", elapsed.coerceIn(0, 86_400_000)).put("switched", previous != null && previous != line)
        previous = line
        if (error == null) preferred = line
        if (at - lastCleanup >= 86400L) {
            db.delete("pending", "atSec < ?", arrayOf((at - 30 * 86400L).toString()))
            lastCleanup = at
        }
        db.execSQL("INSERT INTO pending VALUES(?,?,?)", arrayOf(id, at, row.toString()))
        if (config != null) schedule(10)
    }

    fun batch(): JSONArray {
        val rows = JSONArray()
        db.rawQuery("SELECT event FROM pending ORDER BY rowid LIMIT 24", null).use {
            while (it.moveToNext()) rows.put(JSONObject(it.getString(0)))
        }
        return rows
    }

    fun ack(rows: JSONArray) {
        if (rows.length() == 0) return
        val ids = Array(rows.length()) { rows.getJSONObject(it).getString("id") }
        db.delete("pending", "id IN (${ids.joinToString(",") { "?" }})", ids)
    }

    @Synchronized
    private fun schedule(delay: Long) {
        if (scheduled) return
        scheduled = true
        uploader.schedule(report@{
            synchronized(this) { scheduled = false }
            val active = config?.invoke()
            if (active == null || !active.active || active.url != BuildConfig.AI_URL) return@report
            runCatching {
                val rows = batch()
                if (rows.length() == 0) return@runCatching
                val urls = listOf(
                    "Altare" to BuildConfig.AI_EDGE_URL, "ColoCrossing" to BuildConfig.AI_URL,
                    "RackNerd" to BuildConfig.AI_BACKUP_URL,
                ).filter { it.second.isNotEmpty() }.sortedBy { it.first != preferred }
                val url = urls[failures % urls.size].second
                val target = active.copy(url = url)
                val receipt = if (url == BuildConfig.AI_EDGE_URL) {
                    target.relay(null, null, rows)
                } else {
                    target.connect("/v1/metrics").exchangeAi(rows.toString().toByteArray())
                }
                check(JSONObject(receipt).getInt("received") == rows.length())
                ack(rows)
                failures = 0
                if (rows.length() == 24) schedule(1)
            }.onFailure {
                failures++
                val delaySeconds = when (failures) {
                    1 -> 10L
                    2 -> 30L
                    else -> 120L
                }
                schedule(delaySeconds)
            }
        }, delay, TimeUnit.SECONDS)
    }
}
