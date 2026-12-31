package com.retrsoft.bilisponsorskip

import androidx.annotation.RequiresApi
import android.app.Activity
import android.app.ActivityManager
import android.app.AlertDialog
import android.app.ApplicationExitInfo
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.os.Build
import android.os.Looper
import android.widget.Toast
import java.io.File
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.concurrent.thread

internal object ExitDiagnostics {
    private const val LAST_CRASH = "bss-last-crash.txt"
    private val capturing = AtomicBoolean()

    fun install(app: Context) {
        val previous = Thread.getDefaultUncaughtExceptionHandler() ?: return
        Thread.setDefaultUncaughtExceptionHandler { source, error ->
            try {
                if (error !is OutOfMemoryError && capturing.compareAndSet(false, true)) {
                    runCatching {
                        val file = File(app.noBackupFilesDir, LAST_CRASH)
                        file.writeText(javaSummary(error, source === Looper.getMainLooper().thread))
                    }
                }
            } finally {
                // 记录失败也必须交还宿主原有的崩溃处理器。
                previous.uncaughtException(source, error)
            }
        }
    }

    // 不收集异常消息、参数、线程名、URL 或播放信息。仅保留最近一次异常的位置。
    internal fun javaSummary(error: Throwable, main: Boolean): String = buildString {
        appendLine("${time(System.currentTimeMillis())} · ${if (main) "主线程" else "后台线程"}")
        appendLine("模块 ${BuildConfig.VERSION_NAME}")
        var current: Throwable? = error
        repeat(3) {
            val cause = current ?: return@buildString
            appendLine(cause.javaClass.name)
            for (frame in cause.stackTrace.take(10)) {
                appendLine("  ${frame.className}.${frame.methodName} (${frame.lineNumber})")
            }
            current = cause.cause
        }
    }

    private fun time(ms: Long) = SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.CHINA).format(Date(ms))

    @RequiresApi(30)
    internal fun reason(code: Int) = when (code) {
        ApplicationExitInfo.REASON_CRASH -> "Java 崩溃"
        ApplicationExitInfo.REASON_CRASH_NATIVE -> "原生崩溃"
        ApplicationExitInfo.REASON_ANR -> "应用无响应（ANR）"
        ApplicationExitInfo.REASON_LOW_MEMORY -> "系统内存不足"
        ApplicationExitInfo.REASON_SIGNALED -> "收到终止信号"
        ApplicationExitInfo.REASON_EXIT_SELF -> "应用主动退出"
        ApplicationExitInfo.REASON_EXCESSIVE_RESOURCE_USAGE -> "资源占用过高"
        ApplicationExitInfo.REASON_INITIALIZATION_FAILURE -> "初始化失败"
        ApplicationExitInfo.REASON_USER_REQUESTED -> "用户或系统请求停止"
        ApplicationExitInfo.REASON_USER_STOPPED -> "用户已停止"
        ApplicationExitInfo.REASON_PACKAGE_UPDATED -> "应用更新"
        ApplicationExitInfo.REASON_PACKAGE_STATE_CHANGE -> "应用状态变化"
        else -> "其他或未知原因（$code）"
    }

    internal fun report(app: Context): String = buildString {
        appendLine("系统退出记录 · 主进程")
        if (Build.VERSION.SDK_INT >= 30) {
            val exits = runCatching {
                app.getSystemService(ActivityManager::class.java)
                    .getHistoricalProcessExitReasons(app.packageName, 0, 48)
                    .filter { it.processName == app.packageName }
                    .sortedByDescending { it.timestamp }.take(5)
            }.getOrNull()
            when {
                exits == null -> appendLine("系统记录暂时不可用")
                exits.isEmpty() -> appendLine("暂无主进程退出记录")
                else -> for (item in exits) {
                    appendLine(time(item.timestamp) + " · " + reason(item.reason))
                    append("PID ${item.pid} · 状态 ${item.status}")
                    if (item.pss > 0) append(" · PSS ${item.pss / 1024} MB")
                    appendLine()
                }
            }
        } else {
            appendLine("Android 11 起支持系统退出记录")
        }
        appendLine("\n最近一次 Java 异常 · 请核对时间")
        val trace = runCatching {
            File(app.noBackupFilesDir, LAST_CRASH).takeIf { it.isFile && it.length() <= 32768 }?.readText()
        }.getOrNull()
        append(trace ?: "暂无记录。原生崩溃、系统回收或强制停止可能没有 Java 异常。")
    }

    fun show(activity: Activity) {
        thread(name = "BSS-exit-info", isDaemon = true) {
            val text = runCatching { report(activity.application) }.getOrDefault("诊断信息暂时不可用")
            activity.runOnUiThread {
                if (activity.isFinishing || activity.isDestroyed) return@runOnUiThread
                runCatching {
                    AlertDialog.Builder(activity)
                        .setTitle("退出诊断")
                        .setMessage(text)
                        .setPositiveButton("关闭", null)
                        .setNeutralButton("复制诊断") { _, _ ->
                            val copied = runCatching {
                                activity.getSystemService(ClipboardManager::class.java)
                                    .setPrimaryClip(ClipData.newPlainText("退出诊断", text))
                            }.isSuccess
                            Toast.makeText(activity, if (copied) "已复制" else "复制失败", Toast.LENGTH_SHORT).show()
                        }.show()
                }.onFailure { Log.e("打开退出诊断失败", it) }
            }
        }
    }
}
