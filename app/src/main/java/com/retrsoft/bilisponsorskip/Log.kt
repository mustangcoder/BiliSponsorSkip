package com.retrsoft.bilisponsorskip

import android.app.AndroidAppHelper
import java.io.File
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit
import de.robv.android.xposed.XposedBridge

internal object Log {
    private const val TAG = "BiliSponsorSkip"

    // 按需在宿主进程创建写线程，避免在 Zygote 阶段创建后台线程。
    private val writer by lazy {
        ThreadPoolExecutor(
            0, 1, 30, TimeUnit.SECONDS, ArrayBlockingQueue(256),
            { job -> Thread(job, "BiliSponsorSkip-log").apply { isDaemon = true } },
            ThreadPoolExecutor.DiscardOldestPolicy(),
        )
    }
    private val dateFormat by lazy { SimpleDateFormat("yyyy-MM-dd HH:mm:ss.SSS", Locale.US) }

    fun d(message: String) {
        android.util.Log.d(TAG, message)
        appendToFile("D", message, null)
    }

    fun e(message: String, throwable: Throwable? = null) {
        android.util.Log.e(TAG, message, throwable)
        appendToFile("E", message, throwable)
    }

    private fun appendToFile(level: String, message: String, throwable: Throwable?) {
        // 独立设置页没有 Xposed 运行时，宿主应用初始化前也可能拿不到 Application。
        val application = runCatching { AndroidAppHelper.currentApplication() }.getOrNull() ?: return
        val time = System.currentTimeMillis()
        writer.execute {
            runCatching {
                XposedBridge.log("$TAG: $message")
                throwable?.let(XposedBridge::log)
                val directory = application.getExternalFilesDir(null) ?: application.filesDir
                val file = File(directory, LOG_FILE_NAME)
                if (file.length() >= 4L * 1024 * 1024) {
                    check(file.renameTo(File(directory, "$LOG_FILE_NAME.1"))) { "无法归档诊断日志" }
                }
                val entry = buildString {
                    append(dateFormat.format(Date(time))).append(' ').append(level).append('/').append(TAG)
                    append(": ").append(message).append('\n')
                    if (throwable != null) append(android.util.Log.getStackTraceString(throwable)).append('\n')
                }
                file.appendText(entry, Charsets.UTF_8)
            }.onFailure { android.util.Log.w(TAG, "写入诊断日志失败", it) }
        }
    }

    const val LOG_FILE_NAME = "BiliSponsorSkip.log"
}
